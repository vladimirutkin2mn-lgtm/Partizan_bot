/* Preview and explicitly save planning intent. Never starts research, spend or execution. */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const workspace = $('workspace'), panel = $('workspace-growth-plan');
  if (!workspace || !panel) return;
  const form = $('growth-plan-form'), output = $('growth-plan-result');
  const inputs = ['days', 'budget', 'target', 'cac'].map(name => $('growth-plan-' + name));
  const [days, budget, target, cac] = inputs;
  const tr = (en, ru) => window.PartizanLocale?.t(en, ru) ??
    (document.documentElement.lang === 'ru' ? ru : en);
  const lang = () => document.documentElement.lang === 'ru' ? 'ru-RU' : 'en-US';
  const project = () => $('project-switcher')?.value || new URLSearchParams(location.search).get('project');
  const el = (tag, value, name) => {
    const node = document.createElement(tag);
    if (value != null) node.textContent = value;
    if (name) node.className = name;
    return node;
  };
  const number = value => {
    if (value == null || value === '' || !Number.isFinite(Number(value))) return '—';
    return new Intl.NumberFormat(lang(), {maximumFractionDigits:6}).format(Number(value));
  };
  const money = value => {
    if (value == null || value === '' || !Number.isFinite(Number(value))) return '—';
    const formatter = new Intl.NumberFormat(lang(), {style:'currency',currency:'USD',maximumFractionDigits:6});
    const n = Number(value);
    return n > 0 && n < .000001 ? '<' + formatter.format(.000001) : formatter.format(n);
  };
  const timestamp = value => {
    const date = new Date(value);
    return value && Number.isFinite(date.getTime())
      ? date.toLocaleString(lang(), {dateStyle:'medium',timeStyle:'short',timeZone:'UTC'}) + ' UTC' : '—';
  };
  const eventLabel = value => {
    const labels = {
      BOT_START: ['First recorded bot starts','Первые зафиксированные запуски бота'],
      JOIN: ['First recorded joins or subscriptions','Первые зафиксированные вступления или подписки'],
      SIGNUP: ['First recorded sign-ups','Первые зафиксированные регистрации'],
      ACTIVATED: ['First recorded activations','Первые зафиксированные активации'],
      PAID: ['First recorded paying customers','Клиенты с первой зафиксированной оплатой'],
    };
    return value && labels[value] ? tr(...labels[value]) : tr('Goal not selected','Цель не выбрана');
  };
  const labels = {
    tracking_required: ['To estimate customers and cost per result, connect goal tracking and collect results.',
      'Для прогноза числа клиентов и стоимости результата подключите отслеживание цели и накопите данные.'],
    pilot_required: ['Tracking is connected. More comparable placements are needed to estimate results and cost per result.',
      'Отслеживание подключено. Для прогноза результатов и их стоимости нужны данные по сопоставимым размещениям.'],
    review_required: ['No conversions were recorded in the measured sample. Review the funnel and tracking before expanding.',
      'В измеренной выборке нет конверсий. Проверьте воронку и отслеживание перед увеличением объёма.'],
    configured_max_cac_required: ['Enter a maximum cost per result within the project’s limit.',
      'Укажите максимальную стоимость результата в пределах лимита проекта.'],
    configured_max_cac_invalid: ['Check the maximum cost per result in the project settings before calculating.',
      'Перед расчётом проверьте лимит стоимости результата в настройках проекта.'],
    project_paused: ['The owner paused this project. New placements are on hold.',
      'Владелец приостановил проект. Новые публикации пока недоступны.'],
    goal_selection_invalid: ['Review the saved goal under Goal and tracking before calculating.',
      'Перед расчётом проверьте сохранённую цель в разделе «Цель и отслеживание».'],
    prior_placements_reserved: ['Prior placements and reservations reduce the budget estimate at the current rate.',
      'Из бюджета вычтена оценка прошлых публикаций и броней по текущему тарифу.'],
    managed_forecast_only: ['Only verified availability within the next 24 hours is included. No profiles are reserved or posts authorized.',
      'Учтены только подтверждённые возможности на ближайшие сутки. Расчёт не резервирует профили и не разрешает публикации.'],
    price_required: ['A complete price for the planned work is not established.','Полная стоимость планируемой работы пока не определена.'],
    capacity_required: ['The number of permitted future placements is not established.','Количество доступных размещений с подтверждёнными правами пока не определено.'],
    free_tariff_confirmation_required: ['A free tariff has not been confirmed.','Бесплатный тариф не подтверждён.'],
    supply_limited: ['The plan is limited by the number of distinct eligible placements.',
      'План ограничен числом доступных размещений без повторов.'],
    project_limit: ['The project limit restricts the number of placements.','Объём размещений ограничен правилами проекта.'],
    profile_capacity: ['Available profile slots limit placements.','Объём размещений ограничен доступными слотами профилей.'],
    schedule_limited: ['The available schedule limits placements.','Объём размещений ограничен доступным расписанием.'],
    budget_limited: ['The proposed budget limits placements.','Объём размещений ограничен заданным бюджетом.'],
    account_missing: ['Another eligible profile could increase the available slots.','Дополнительный подходящий профиль может увеличить число доступных слотов.'],
    max_cac_exceeded: ['The forecast cannot meet the specified maximum cost per result.','Прогноз не укладывается в заданную максимальную стоимость результата.'],
    product_not_confirmed: ['Review the product before relying on the plan.','Проверьте карточку продукта перед планированием.'],
    product_scope_ambiguous: ['The current product could not be established.','Не удалось определить актуальную версию продукта.'],
    goal_selection_required: ['Select which result to measure.','Выберите целевое событие.'],
    goal_measurement_required: ['The selected goal is not yet verified.','Измерение выбранной цели ещё не подтверждено.'],
    goal_cohort_unavailable: ['Comparable acquisition and placement observations are not available.','Нет сопоставимых данных о размещениях и привлечении.'],
    telegram_not_selected: ['Telegram placements are outside this forecast.','Размещения в Telegram не входят в этот прогноз.'],
    telegram_channel_off: ['The forecast excludes Telegram because the channel is off.','Telegram выключен в разделе «Каналы» и исключён из расчёта.'],
    forecast_channels_missing: ['The product has no channel list for the placement forecast. Search and drafts follow your channel settings.',
      'У продукта нет списка каналов для прогноза размещений. Поиск и черновики зависят от настроек в разделе «Каналы».'],
    telegram_excluded_from_forecast: ['The product’s forecast does not include Telegram. Search and drafts follow your channel settings.',
      'Telegram не входит в прогноз размещений для продукта. Поиск и черновики зависят от настроек в разделе «Каналы».'],
    telegram_connection_unavailable: ['A usable Telegram connection has not been verified.','Подключение Telegram для продвижения пока не подтверждено.'],
    telegram_authorization_missing: ['Telegram execution permissions have not been established.','Разрешения на выполнение действий Telegram пока не подтверждены.'],
    telegram_capacity_unverified: ['Known communities do not establish how many placements are permitted.','Сохранённые сообщества не определяют число разрешённых размещений.'],
    telegram_tariff_incomplete: ['Only a partial execution fee is known; the complete planning tariff is missing.','Известна только часть тарифа. Полная стоимость продвижения ещё не установлена.'],
    planning_evidence_invalid: ['The calculation basis needs to be refreshed.','Исходные данные для расчёта требуют обновления.'],
    wallet_spendable_shortfall: ['The currently available balance is below the proposed spend.','Доступный сейчас баланс меньше расчётных расходов.'],
    wallet_launch_limit_shortfall: ['The remaining launch limit is below the proposed spend.','Оставшийся лимит запуска меньше расчётных расходов.'],
    wallet_unavailable: ['The project balance could not be established.','Не удалось определить доступный баланс проекта.'],
    wallet_reconciliation_required: ['Pending financial reconciliation restricts new spend.','До сверки финансовых операций новые расходы ограничены.'],
    budget_or_target_required: ['Enter a budget, a target, or both.','Укажите бюджет, цель или оба параметра.'],
    product_required: ['Review the current product to establish a planning basis.','Проверьте актуальную карточку продукта.'],
    goal_required: ['Select which result to measure.','Выберите целевое событие.'],
    mechanism_unsupported: ['The forecast currently covers Telegram community placements only.','Сейчас прогноз охватывает только размещения в сообществах Telegram.'],
    target_or_budget_required: ['Enter a budget, a target, or both.','Укажите бюджет, цель или оба параметра.'],
    planning_inputs_required: ['Enter a budget, a target, or both.','Укажите бюджет, цель или оба параметра.'],
  };
  let activeProject = null, ready = false, envelope = null, dirty = false;
  let telegram = null, customPreview = false;
  const channelSummary = el('p',null,'growth-plan-meta');
  channelSummary.id = 'growth-plan-telegram';
  panel.querySelector('.growth-plan-header').after(channelSummary);
  // Mirror Channels, never infer posting permission from AUTO or a forecast.
  function showTelegram() {
    const info = telegram;
    const mode = info?.channel?.mode;
    const parts = [];
    if (info?.channelUnavailable) parts.push(tr('Telegram settings unavailable','Настройки Telegram недоступны'));
    else if (mode === 'OFF') parts.push(tr('Telegram off','Telegram выключен'));
    else if (mode === 'RESEARCH_ONLY') parts.push(tr('Telegram · research only','Telegram · только поиск'));
    else if (mode === 'AUTO') {
      parts.push(tr('Telegram on','Telegram включён'));
      if (info.automationUnavailable) parts.push(tr('permissions unavailable','разрешения неизвестны'));
      else if (info.automationStatus === 'PAUSED') parts.push(tr('publishing paused','публикации на паузе'));
      else if (['REVOKED','DISABLED'].includes(info.automationStatus))
        parts.push(tr('publishing permission off','разрешение на публикации выключено'));
      else if (info.automationStatus === 'ENABLED') {
        if (info.reviewPolicy === 'REQUIRE_APPROVAL')
          parts.push(tr('each message needs your approval','каждое сообщение требует вашего согласования'));
        else if (info.reviewPolicy === 'AUTOMATIC')
          parts.push(tr('automatic approval selected','выбрано автоматическое согласование'));
        if (typeof info.groupJoins === 'boolean') parts.push(info.groupJoins
          ? tr('automatic joins allowed','автовступления разрешены')
          : tr('automatic joins off','автовступления выключены'));
      }
    }
    channelSummary.hidden = !parts.length;
    channelSummary.textContent = parts.join(' · ');
  }
  let pending = null, generation = 0, inFlight = null, expiredTimer = null;
  let loadFailed = false, noticeCode = '', savedHere = false, saveRetry = null;
  const notices = {
    loading: ['Reading the current plan…','Загружаем текущий план…'],
    calculating: ['Calculating your estimate…','Рассчитываем прогноз…'],
    saving: ['Saving this version…','Сохраняем версию…'],
    changed: ['Inputs changed. Calculate again before saving.','Параметры изменены. Пересчитайте план перед сохранением.'],
    stale: ['Project data changed or the estimate expired. Calculate again.','Данные проекта изменились или срок прогноза истёк. Пересчитайте план.'],
    load_error: ['The plan could not be read. Retry to get current project data.','Не удалось загрузить план. Повторите запрос актуальных данных проекта.'],
    calculate_error: ['The estimate could not be calculated. Please check the inputs and retry.','Не удалось рассчитать прогноз. Проверьте параметры и повторите попытку.'],
    save_error: ['The save could not be confirmed. Retry saving this same version or recalculate.','Сохранение не подтверждено. Повторите сохранение этой версии или пересчитайте план.'],
    missing_input: ['Enter a budget, a target, or both.','Укажите бюджет, цель или оба параметра.'],
    invalid_money: ['Use nonnegative USD amounts with up to nine whole-number digits and six decimal places.',
      'Укажите неотрицательные суммы в USD: до девяти цифр целой части и шести после запятой.'],
    saved: ['Plan version saved. Promotion settings and spending permissions are unchanged.','Версия плана сохранена. Настройки продвижения и разрешения на расходы не изменены.'],
  };
  const errorNotices = new Set(['stale','load_error','calculate_error','save_error','missing_input','invalid_money']);
  const visible = () => !workspace.classList.contains('hidden') && !panel.hasAttribute('data-design-hidden');
  const current = id => ready && id && id === activeProject && id === project() && !workspace.classList.contains('hidden');
  const unexpired = () => Boolean(envelope?.expires_at && Date.parse(envelope.expires_at) > Date.now());
  const validQuote = () => Boolean(envelope && !dirty && unexpired());
  function updateControls() {
    const blocked = !ready || pending === 'loading' || pending === 'saving' || loadFailed;
    inputs.forEach(input => { input.disabled = blocked; });
    $('growth-plan-calculate').disabled = blocked || Boolean(pending);
    $('growth-plan-save').disabled = blocked || Boolean(pending) || !validQuote() ||
      envelope?.can_save !== true || savedHere;
    $('growth-plan-retry').hidden = !loadFailed;
    const message = noticeCode ? notices[noticeCode] : null;
    const node = $('growth-plan-notice');
    node.hidden = !message;
    node.textContent = message ? tr(...message) : '';
    node.toggleAttribute('data-error', errorNotices.has(noticeCode));
    panel.setAttribute('aria-busy', String(Boolean(pending)));
    const version = envelope?.current_version;
    const status = pending ? tr('Working…','Подождите…')
      : version ? (version.stale ? tr('Saved · review needed','Сохранён · требуется проверка') : tr('Saved plan','Сохранённый план'))
      : tr('Planning only','Только планирование');
    $('growth-plan-state').textContent = status;
  }
  function translate() {
    const copy = {
      title:['Growth plan','План привлечения'],
      intro:['Enter a budget and a period to estimate Telegram placements. Tracking is optional for this estimate.',
        'Укажите бюджет и срок, чтобы оценить число размещений в Telegram без подключения целей.'],
      'event-label':['Measurement goal','Целевое событие'], tracking:['Goal and tracking →','Цель и отслеживание →'],
      'days-label':['Days','Дни'], 'budget-label':['Budget, USD','Бюджет, USD'],
      'target-label':['Target results','Целевое число результатов'],
      'cac-label':['Max. cost per result, USD','Макс. стоимость результата, USD'],
      calculate:['Calculate','Рассчитать'], save:['Save plan','Сохранить план'],
      'save-note':['Saving a plan does not spend money or start promotion.','Сохранение плана не расходует деньги и не запускает продвижение.'],
      retry:['Retry loading plan','Повторить загрузку плана'],
    };
    for (const [key, pair] of Object.entries(copy)) $('growth-plan-' + key).textContent = tr(...pair);
    target.placeholder = cac.placeholder = tr('Optional','По желанию');
    render();
    updateControls();
  }
  function metric(label, value, note) {
    const node = el('div');
    node.append(el('span',label),el('strong',value));
    if (note) node.append(el('small',note));
    return node;
  }
  function fact(label, value, name) {
    const node = el('div',null,name);
    node.append(el('dt',label),el('dd',value));
    return node;
  }
  function optionsTable(quote) {
    const all = Array.isArray(quote?.options) ? quote.options : [];
    if (all.length < 2) return null;
    const selected = quote.selected?.profiles;
    // Keep the chosen portfolio and the endpoints visible without creating a huge table.
    const rows = all.length <= 20 ? all : all.filter((option,i) =>
      i < 16 || i === all.length - 1 || (selected != null && Math.abs(option.profiles-selected) <= 1));
    const details = el('details',null,'growth-plan-options');
    details.append(el('summary',tr('Compare profile counts','Сравнить число профилей')));
    const scroll = el('div'), table = el('table'), head = el('thead'), header = el('tr'), body = el('tbody');
    const columns = [
      [tr('Profiles','Профили'), option => number(option.profiles)],
      [tr('Placements','Размещения'), option => number(option.actions)],
    ];
    if (quote.status === 'ready') columns.push([tr('Expected results','Ожидаемые результаты'), option => number(option.expected_customers)]);
    columns.push([tr('Estimated cost','Расходы'), option => money(option.spend_usd)]);
    for (const [label] of columns) {
      const th = el('th',label); th.scope = 'col'; header.append(th);
    }
    head.append(header);
    for (const option of rows) {
      const row = el('tr');
      row.toggleAttribute('data-selected', selected === option.profiles);
      for (const [,format] of columns) row.append(el('td',format(option)));
      body.append(row);
    }
    table.append(head,body); scroll.append(table); details.append(scroll);
    if (rows.length !== all.length) details.append(el('p',
      tr('Some intermediate portfolios are omitted.','Некоторые промежуточные варианты не показаны.'),'growth-plan-meta'));
    if (!quote.selected) details.append(el('p',
      tr('These are conditional work estimates. No profile count has been selected.',
        'Это условные оценки объёма работы. Число профилей пока не выбрано.'),'growth-plan-meta'));
    return details;
  }
  function render() {
    showTelegram();
    output.replaceChildren();
    $('growth-plan-event').textContent = envelope?.diagnostics?.includes('goal_selection_invalid')
      ? tr('Goal needs review','Проверьте цель') : eventLabel(envelope?.goal_event);
    output.hidden = !envelope;
    if (!envelope) return;
    const {quote, wallet = {}, facts = {}, current_version: version} = envelope;
    const usableQuote = !dirty && unexpired() ? quote : null;
    const selected = usableQuote?.selected;
    const awaitingInputs = !quote && envelope.request.budget_usd == null &&
      envelope.request.target_customers == null && envelope.request.max_cac_usd == null &&
      envelope.diagnostics?.includes('target_or_budget_required') &&
      !envelope.diagnostics.includes('configured_max_cac_required');
    const volumeOnly = ['tracking_required','pilot_required'].includes(usableQuote?.status) &&
      envelope.request.budget_usd != null && envelope.request.target_customers == null &&
      envelope.request.max_cac_usd == null;
    if (version) {
      const savedText = tr('Saved version','Сохранённая версия') + ' ' + number(version.revision) + ' · ' + timestamp(version.saved_at);
      output.append(el('p',savedText + (version.stale ? tr(' · current inputs need review',' · актуальность данных нужно проверить') : ''),'growth-plan-meta'));
      const savedOption = version.quote?.selected;
      if (savedOption) {
        const summary = savedOption.expected_customers == null
          ? tr('Placements in saved plan · ','Размещений в сохранённом плане · ') + number(savedOption.actions)
          : tr('Expected results at save · ','Ожидаемые результаты при сохранении · ') + number(savedOption.expected_customers);
        output.append(el('p',summary + ' · ' + money(savedOption.spend_usd),'growth-plan-meta'));
      }
    }
    if (!dirty && !unexpired()) {
      output.append(el('p',tr('This estimate has expired. Recalculate before using it.','Срок прогноза истёк. Пересчитайте его перед использованием.'),'growth-plan-meta'));
    } else if (!dirty) {
      const metrics = el('div',null,'growth-plan-metrics');
      const missing = tr('Not established','Не определено');
      metrics.append(
        volumeOnly
          ? metric(tr('Planned placements','Размещений по плану'),number(selected?.actions),
            envelope.diagnostics?.includes('managed_forecast_only')
              ? tr('Telegram · up to 24 hours','Telegram · до 24 ч')
              : 'Telegram · ' + number(envelope.request.days) + tr(envelope.request.days === 1 ? ' day' : ' days',' дн.'))
          : metric(tr('Expected results','Ожидаемые результаты'),number(selected?.expected_customers),
            usableQuote?.status === 'ready' && selected ? tr('Estimate, not a guarantee','Расчётная оценка') : missing),
        metric(tr('Estimated spend','Расчётные расходы'),money(selected?.spend_usd),
          selected?.unspent_usd == null ? missing : tr('Budget left: ','Остаток бюджета: ') + money(selected.unspent_usd)),
        metric(volumeOnly ? tr('Profiles needed','Требуется профилей') : tr('Selected profiles','Выбранные профили'),
          number(selected?.profiles),volumeOnly ? null
            : selected?.actions == null ? missing : tr('Placements: ','Размещений: ') + number(selected.actions)));
      if (!awaitingInputs) output.append(metrics);
      if (selected?.cac_usd != null) output.append(el('p',
        tr('Estimated cost per result: ','Расчётная стоимость результата: ') + money(selected.cac_usd),'growth-plan-meta'));
      if (usableQuote?.required_actions != null) {
        const needed = tr('To reach the target: ','Для выполнения цели: ') + number(usableQuote.required_actions) +
          tr(' placements',' размещений') + (usableQuote.required_budget_usd == null ? '' : ' · ' + money(usableQuote.required_budget_usd));
        output.append(el('p',needed + (selected?.goal_gap == null ? '' : tr(' · remaining gap: ',' · недостаёт результатов: ') + number(selected.goal_gap))));
      }
      const reasons = new Set([
        ...(Array.isArray(envelope.diagnostics) ? envelope.diagnostics : []),
        ...(Array.isArray(usableQuote?.reasons) ? usableQuote.reasons : []),
        ...(usableQuote?.status && usableQuote.status !== 'ready' ? [usableQuote.status] : []),
      ]);
      if (envelope.mechanism_supported === false) reasons.add('mechanism_unsupported');
      if (['telegram_not_selected','telegram_channel_off','forecast_channels_missing',
        'telegram_excluded_from_forecast','product_required'].some(code => reasons.has(code)))
        reasons.delete('mechanism_unsupported');
      reasons.delete('goal_limit'); // Reaching the target is not a growth blocker.
      // On first load the server has no scenario yet. A budget can be entered without a goal.
      if (awaitingInputs && !envelope.goal_event) {
        reasons.delete('goal_required');
        reasons.delete('goal_selection_required');
      }
      if (reasons.has('goal_selection_invalid')) {
        reasons.delete('goal_required');
        reasons.delete('goal_selection_required');
        reasons.delete('goal_measurement_required');
      }
      if (reasons.has('configured_max_cac_invalid')) reasons.delete('configured_max_cac_required');
      if (reasons.has('tracking_required') || !envelope.goal_event) reasons.delete('goal_measurement_required');
      if (reasons.has('pilot_required')) reasons.delete('goal_cohort_unavailable');
      if (reasons.has('telegram_tariff_incomplete')) reasons.delete('price_required');
      if (reasons.has('capacity_required')) reasons.delete('telegram_capacity_unverified');
      const readable = [...new Set([...reasons].map(code => labels[code] && tr(...labels[code])).filter(Boolean))];
      if (!selected && !readable.length) readable.push(tr('A reliable forecast is not yet available.','Достоверный прогноз пока недоступен.'));
      if (readable.length) {
        const list = el('ul',null,'growth-plan-limits');
        readable.forEach(value => list.append(el('li',value)));
        output.append(list);
      }
      const options = optionsTable(usableQuote);
      if (options) output.append(options);
      output.append(el('p',tr('Estimate as of ','Расчёт на ') + timestamp(envelope.as_of),'growth-plan-meta'));
    } else {
      output.append(el('p',tr('Calculate with the edited inputs to see a new estimate.','Рассчитайте план с новыми параметрами.'),'growth-plan-meta'));
    }

    const past = el('dl',null,'growth-plan-facts');
    const previousDays = number(facts.period_days);
    past.append(
      fact(tr('Recorded goal results · previous ','Зафиксированные результаты цели · за ') + previousDays + tr(' days',' дн.'),
        number(facts.goal_count)),
      fact(tr('Confirmed Telegram placements · previous ','Подтверждённые размещения Telegram · за ') + previousDays + tr(' days',' дн.'),
        number(facts.confirmed_telegram_publications)),
      fact(tr('Telegram placement fees charged · previous ','Списанные комиссии за размещения в Telegram · за ') + previousDays + tr(' days',' дн.'),
        money(facts.observed_telegram_execution_fees_usd),'growth-plan-fees'),
      fact(tr('Available for new spend now','Доступно для новых расходов сейчас'), money(wallet.spendable_usd)),
      fact(tr('Remaining launch limit','Остаток лимита запуска'),money(wallet.launch_limit_remaining_usd)));
    output.append(past);
    if (wallet.reconciliation_required) output.append(el('p',tr(...labels.wallet_reconciliation_required),'growth-plan-meta'));
    if (!volumeOnly && !awaitingInputs && facts.goal_count == null) output.append(el('p',tr('Missing measurement data is unavailable, not a recorded zero.',
      'При отсутствии данных результат не определён. Это не подтверждённый ноль.'),'growth-plan-meta'));
  }
  function clearExpiry() {
    if (expiredTimer !== null) window.clearTimeout(expiredTimer);
    expiredTimer = null;
  }
  function scheduleExpiry() {
    clearExpiry();
    if (!unexpired()) return;
    expiredTimer = window.setTimeout(() => {
      noticeCode = 'stale'; saveRetry = null; render(); updateControls();
    }, Math.min(Date.parse(envelope.expires_at) - Date.now() + 5, 2147483647));
  }
  function stopRequest() {
    ++generation;
    inFlight?.abort();
    inFlight = null;
    pending = null;
  }
  function reset(id = null, preserve = false) {
    stopRequest(); clearExpiry();
    telegram = null; customPreview = false;
    activeProject = id; ready = false; loadFailed = false; envelope = null; savedHere = false; saveRetry = null;
    noticeCode = '';
    dirty = preserve;
    if (!preserve) {
      days.value = '30'; budget.value = target.value = cac.value = '';
    }
    panel.hidden = !id;
    render(); updateControls();
  }
  function setInputs(value = {}) {
    days.value = value.days ?? '30';
    budget.value = value.budget_usd ?? '';
    target.value = value.target_customers ?? '';
    cac.value = value.max_cac_usd ?? '';
  }
  function values() {
    return {
      days:Number(days.value), budget_usd:budget.value || null,
      target_customers:target.value ? Number(target.value) : null, max_cac_usd:cac.value || null,
    };
  }
  function accept(data, mode) {
    envelope = data;
    customPreview = mode === 'calculating';
    savedHere = mode === 'saving' || (mode === 'loading' && Boolean(data.current_version) && !data.current_version.stale);
    // Keep unsubmitted edits on a same-project workspace refresh.
    if (mode !== 'loading' || !dirty) {
      setInputs(data.request); dirty = false;
    }
    saveRetry = null;
    scheduleExpiry();
    render();
  }
  async function request(mode, endpoint, method = 'GET', body) {
    const id = activeProject;
    if (!current(id)) return;
    stopRequest();
    const token = generation, controller = new AbortController();
    inFlight = controller; pending = mode;
    noticeCode = mode; loadFailed = false;
    updateControls();
    const isCurrent = () => generation === token && current(id);
    const timeout = window.setTimeout(() => controller.abort(), 15000);
    try {
      const url = '/customer/workspace/' + encodeURIComponent(id) + endpoint;
      const options = {method,credentials:'same-origin',signal:controller.signal,cache:'no-store'};
      if (body !== undefined) {
        options.headers = {'Content-Type':'application/json'};
        options.body = JSON.stringify(body);
      }
      const response = await fetch(url,options);
      if (!isCurrent()) return;
      if (!response.ok) {
        if ([401,403,404].includes(response.status)) {
          reset(); return;
        }
        if (response.status === 409) {
          clearExpiry(); envelope = null; saveRetry = null; dirty = true; savedHere = false;
          noticeCode = 'stale'; render(); return;
        }
        throw new Error('Growth plan request failed');
      }
      const data = await response.json();
      if (!isCurrent()) return;
      if (!data || data.project_id !== id || !data.request || data.execution_authorized !== false) {
        throw new Error('Invalid or mismatched growth plan response');
      }
      accept(data,mode);
      noticeCode = mode === 'saving' ? 'saved' : dirty ? 'changed' : '';
    } catch (_) {
      if (!isCurrent()) return;
      if (mode === 'loading') {
        envelope = null; loadFailed = true; noticeCode = 'load_error';
      } else if (mode === 'saving') {
        // The idempotency key remains bound to this preview for retry.
        noticeCode = 'save_error';
      } else {
        envelope = null; dirty = true; saveRetry = null; noticeCode = 'calculate_error';
      }
      render();
    } finally {
      window.clearTimeout(timeout);
      if (isCurrent()) {
        inFlight = null; pending = null; updateControls();
      }
    }
  }
  function ensureLoaded() {
    if (!current(activeProject) || !visible()) return;
    const summary = $('workspace-strategy-summary');
    if (summary?.parentNode === panel.parentNode && panel.nextElementSibling !== summary) summary.before(panel);
    panel.hidden = false;
    if (!envelope && !dirty && !pending && !loadFailed) request('loading','/growth-plan');
    else if (!envelope && dirty && !pending && !loadFailed && !noticeCode) request('loading','/growth-plan');
  }
  form.addEventListener('input', () => {
    if (pending === 'saving' || pending === 'loading') return;
    dirty = true; savedHere = false; saveRetry = null;
    if (pending) stopRequest();
    noticeCode = 'changed';
    render(); updateControls();
  });
  form.addEventListener('submit', event => {
    event.preventDefault();
    if (!current(activeProject) || pending || !form.reportValidity()) return;
    const body = values();
    if ([body.budget_usd,body.max_cac_usd].some(value => value !== null && !/^\d{1,9}(?:\.\d{1,6})?$/.test(value))) {
      noticeCode = 'invalid_money'; updateControls(); return;
    }
    if (body.budget_usd == null && body.target_customers == null) {
      noticeCode = 'missing_input'; updateControls(); return;
    }
    dirty = true; savedHere = false; saveRetry = null;
    render();
    request('calculating','/growth-plan/preview','POST',body);
  });
  $('growth-plan-save').addEventListener('click', () => {
    if (!current(activeProject) || pending || !validQuote() || envelope.can_save !== true || savedHere) return;
    // Never accept form values that differ from the preview's reviewed request.
    if (JSON.stringify(values()) !== JSON.stringify({
      days:Number(envelope.request.days), budget_usd:envelope.request.budget_usd ?? null,
      target_customers:envelope.request.target_customers ?? null, max_cac_usd:envelope.request.max_cac_usd ?? null,
    })) {
      dirty = true; noticeCode = 'changed'; render(); updateControls(); return;
    }
    if (!saveRetry) {
      const idempotencyKey = window.crypto.randomUUID?.() ??
        Array.from(window.crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2,'0')).join('');
      saveRetry = {...values(), snapshot_hash:envelope.snapshot_hash, as_of:envelope.as_of,
        expected_revision:envelope.current_version?.revision ?? 0, idempotency_key:idempotencyKey};
    }
    request('saving','/growth-plans','POST',saveRetry);
  });
  $('growth-plan-tracking').addEventListener('click', () => {
    // The V3 acquisition presentation handles data-open-goal on the current view.
    // Legacy results views may lack measured acquisition, so open the same native panel directly.
    if (document.body.classList.contains('workspace-v3')) return;
    window.dispatchEvent(new CustomEvent('partizan:workspace-navigate',{detail:{section:'results'}}));
    const connection = $('results-connection');
    if (connection) {
      connection.open = true;
      connection.querySelector('summary')?.focus();
    }
  });
  $('growth-plan-retry').addEventListener('click', () => {
    if (current(activeProject) && !pending) request('loading','/growth-plan');
  });
  function receive(event) {
    const id = event.detail?.projectId;
    if (!id || id !== project() || event.detail?.data?.project?.project_id !== id) return;
    if (id !== activeProject) reset(id);
    ready = true;
    if (!telegram) window.dispatchEvent(new CustomEvent('partizan:launch-state-request',{detail:{projectId:id}}));
    updateControls(); ensureLoaded();
  }
  window.addEventListener('partizan:channel-launch-state', event => {
    const info = event.detail;
    if (!current(info?.projectId)) return;
    const before = telegram?.channel?.mode, after = info.channel?.mode;
    // A changed switch invalidates the quote, never a partially entered budget.
    if (before && after && before !== after && pending !== 'saving' && (envelope || pending)) {
      reset(activeProject,dirty || customPreview);
      ready = true;
    }
    telegram = info;
    showTelegram();
    ensureLoaded();
  });
  window.addEventListener('partizan:workspace-loading', event => {
    const id = event.detail?.projectId;
    if (!id || id !== project()) return;
    reset(id, id === activeProject && dirty);
  });
  window.addEventListener('partizan:workspace-refresh-failed', event => {
    if (event.detail?.projectId === activeProject) reset();
  });
  $('project-switcher')?.addEventListener('change', () => reset(), true);
  window.addEventListener('partizan:workspace-snapshot', receive);
  window.addEventListener('partizan:workspace-ready', receive);
  window.addEventListener('partizan:workspace-navigate', () => queueMicrotask(ensureLoaded));
  window.addEventListener('hashchange', () => queueMicrotask(ensureLoaded));
  window.addEventListener('partizan:languagechange', translate);
  const observer = new MutationObserver(() => {
    if (workspace.classList.contains('hidden')) {
      if (activeProject) reset();
    } else ensureLoaded();
  });
  observer.observe(workspace,{attributes:true,attributeFilter:['class','data-page']});
  observer.observe(panel,{attributes:true,attributeFilter:['data-design-hidden']});
  reset(); translate();
  window.dispatchEvent(new CustomEvent('partizan:workspace-snapshot-request'));
})();
