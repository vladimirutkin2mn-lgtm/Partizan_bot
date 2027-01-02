/* Owner-scoped enrollment and optional draft planning. No send, join or profile controls. */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const entry = $('settings-telegram-pool'), dialog = $('telegram-pool'), workspace = $('workspace');
  if (!entry || !dialog || !workspace) return;
  const body = $('telegram-pool-body'), notice = $('telegram-pool-notice'), exit = $('telegram-pool-close');
  const tr = (en, ru) => document.documentElement.lang === 'ru' ? ru : en;
  const project = () => $('project-switcher')?.value || new URLSearchParams(location.search).get('project');
  const idempotencyKey = () => crypto.randomUUID?.() ??
    Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
  const uuid = value => typeof value === 'string' && /^[a-f\d]{8}(?:-[a-f\d]{4}){3}-[a-f\d]{12}$/i.test(value);
  const el = (tag, text, className) => {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (className) node.className = className;
    return node;
  };
  const button = (label, click, primary = false) => {
    const node = el('button', label, primary ? 'button' : 'text-button');
    node.type = 'button';
    node.addEventListener('click', click);
    return node;
  };
  const masked = row => /^\+\*{3,11}\d{4}$/.test(row.phone_mask) ? row.phone_mask : '••••';
  const valid = row => uuid(row?.id) && Number.isSafeInteger(row.revision) && row.revision >= 0;
  const challenge = row => ['CODE_REQUIRED','PASSWORD_REQUIRED'].includes(row.status) && uuid(row.attempt_id);
  const expired = row => Date.parse(row.expires_at) <= Date.now();
  const active = row => row.status === 'AUTHORIZED' && row.session_status === 'ACTIVE';
  const time = stamp => new Date(stamp).toLocaleString(tr('en-GB','ru-RU'), {dateStyle:'short',timeStyle:'medium'});
  let scope = null, request = null, accounts = [], allocation = null, expiryTimer;

  function current() {
    const urlProject = new URLSearchParams(location.search).get('project');
    return scope && scope.project === project() && (!urlProject || urlProject === scope.project)
      && !entry.hidden && !workspace.classList.contains('hidden');
  }
  function clearBody(message = '', error = false) {
    clearTimeout(expiryTimer);
    const field = body.querySelector('input');
    if (field) field.value = '';
    body.replaceChildren();
    notice.textContent = message;
    notice.hidden = !message;
    notice.toggleAttribute('data-error', error);
  }
  function close() {
    request?.abort();
    request = null;
    accounts = [];
    allocation = null;
    clearBody();
    if (dialog.open) dialog.close();
  }
  function reset() {
    scope = null;
    entry.hidden = true;
    close();
  }
  function message(code) {
    switch (code) {
      case 'INVALID_PHONE': case 'PHONE_INVALID':
        return tr('Check the number and its country code.', 'Проверьте номер и код страны.');
      case 'PHONE_UNAVAILABLE':
        return tr('This number cannot be added again. Check your list.', 'Этот номер нельзя добавить ещё раз. Проверьте список.');
      case 'INVALID_CODE': case 'CODE_INVALID':
        return tr('Telegram did not accept the code.', 'Telegram не принял код.');
      case 'PASSWORD_INVALID': case 'INVALID_PASSWORD':
        return tr('Telegram did not accept the password.', 'Telegram не принял пароль.');
      case 'CODE_EXPIRED': case 'ATTEMPT_EXPIRED':
        return tr('The code expired.', 'Срок действия кода истёк.');
      case 'POOL_LIMIT_REACHED':
        return tr('Account limit reached. Contact support.', 'Достигнут лимит аккаунтов. Обратитесь в поддержку.');
      case 'COOLDOWN': case 'FLOOD_WAIT': case 'RATE_LIMITED':
        return tr('Too many attempts. Try again later.', 'Слишком много попыток. Повторите позже.');
      default:
        return tr('Refresh the list to check the latest status.', 'Обновите список, чтобы проверить статус входа.');
    }
  }
  function status(row) {
    if (active(row)) return row.account_status === 'NEEDS_SETUP'
      ? tr('Added to the pool. The profile needs setup.', 'Добавлен в пул. Нужно настроить профиль.')
      : tr('Added to the pool', 'Добавлен в пул');
    if (expired(row) && (challenge(row) || row.status === 'STARTING')) return message('CODE_EXPIRED');
    if (expired(row) && ['VERIFYING_CODE','VERIFYING_PASSWORD'].includes(row.status))
      return tr('Sign-in needs manual review. Contact support.', 'Нужно проверить вход вручную. Обратитесь в поддержку.');
    switch (row.status) {
      case 'PENDING': return tr('Waiting for sign-in', 'Вход ещё не начат');
      case 'CODE_REQUIRED': return tr('Waiting for a code', 'Ожидает код');
      case 'PASSWORD_REQUIRED': return tr('Waiting for a two-step verification password', 'Ожидает пароль двухэтапной аутентификации');
      case 'STARTING': case 'VERIFYING_CODE': case 'VERIFYING_PASSWORD':
        return tr('Sign-in in progress. Refresh to check.', 'Вход выполняется. Обновите список.');
      case 'EXPIRED': return message('CODE_EXPIRED');
      case 'RETRY_REQUIRED': return tr('A new code is needed.', 'Нужно запросить новый код.');
      case 'IDENTITY_CONFLICT': return tr('Account already in use or identity mismatch.', 'Аккаунт уже используется или данные не совпадают.');
      case 'BLOCKED': return row.error_code === 'PHONE_INVALID' ? message(row.error_code)
        : tr('Sign-in unavailable. Contact support.', 'Вход недоступен. Обратитесь в поддержку.');
      default: return tr('Sign-in needs review. Contact support.', 'Нужно проверить вход. Обратитесь в поддержку.');
    }
  }
  const handle = value => typeof value === 'string' && /^[a-zA-Z][a-zA-Z0-9_]{0,63}$/.test(value) ? '@' + value : '';
  const count = value => Number.isSafeInteger(value) && value >= 0;
  const registrationScope = () => tr(
    'Your current sender stays connected. New accounts remain unassigned. Joining groups and sending messages stay off for them.',
    'Текущий отправитель останется подключённым. Новый аккаунт останется в пуле без назначения проекту, вступлений и отправки сообщений.');
  const allocationError = () => tr('Refresh the list to check auto-selection.', 'Обновите список, чтобы проверить автоподбор.');
  const decisionTitles = {
    CHECKING:['Checking access to discussions', 'Проверяем доступ к обсуждениям'],
    NEED_DATA:['More data needed', 'Пока недостаточно данных'],
    KEEP_ONE:['One account is enough', 'Достаточно одного аккаунта'],
    ADD_SECOND:['A second account would help', 'Второй аккаунт даст прирост'],
    ASSIGNED:['Second account assigned to drafts', 'Второй аккаунт подключён к черновикам'],
    PAUSED:['Planning paused', 'Расчёт на паузе'],
    BLOCKED:['Assignment unavailable', 'Назначение недоступно'],
  };
  // Use the first actionable explanation. Never display provider output or internal reason codes.
  const explanations = [
    ['STALE', 'Refresh the list for a new comparison.', 'Обновите список для нового сравнения.'],
    ['PROJECT_PAUSED PROJECT_INACTIVE PROJECT_STOPPED', 'The project is paused or inactive.', 'Проект на паузе или отключён.'],
    ['TELEGRAM_CHANNEL_INACTIVE', 'Telegram is off for this project.', 'Telegram для проекта выключен.'],
    ['TELEGRAM_MANUAL_REVIEW_REQUIRED',
      'Auto-selection requires manual approval of each message.',
      'Для автоподбора нужно согласовывать каждую отправку.'],
    ['TELEGRAM_DRAFTS_DISABLED TELEGRAM_MANDATE_INACTIVE TELEGRAM_AUTHORIZATION_MISSING',
      'Check permission to prepare Telegram drafts.', 'Проверьте разрешение на подготовку черновиков в Telegram.'],
    ['NO_CURRENT CURRENT_SENDER_UNAVAILABLE', 'Check the current sender in Channels.', 'Проверьте основного отправителя в разделе «Каналы».'],
    ['POOL_ACCESS_REQUIRED', 'Access to the pool is required.', 'Нужен доступ к пулу.'],
    ['POOL_ACCOUNT_RESERVED', 'The other account is busy.', 'Другой аккаунт занят.'],
    ['POOL_ACCOUNT_RESTRICTED', 'Telegram restricts the other account.', 'Telegram ограничил работу другого аккаунта.'],
    ['POOL_PROFILE_REQUIRED', 'The other profile needs setup.', 'Нужно настроить второй профиль.'],
    ['RECHECK_REQUIRED', 'The comparison is unavailable. Refresh the list.', 'Сравнение временно недоступно. Обновите список.'],
    ['POOL_SESSION_RECHECK_REQUIRED', 'The second account needs a fresh check.', 'Нужно повторно проверить второй аккаунт.'],
    ['NO_CANDIDATE POOL_ACCOUNT_UNAVAILABLE POOL_ACCOUNT_MISSING', 'No other account is ready in the pool.', 'В пуле нет свободного аккаунта, готового к работе.'],
    ['BUDGET_LIMIT BUDGET_EXHAUSTED', 'The budget limits both options.', 'Доступный бюджет ограничивает оба варианта.'],
    ['TELEGRAM_LIMIT_REACHED', 'The shared project limit is exhausted; no new drafts.',
      'Общий лимит проекта исчерпан. Новые черновики пока не нужны.'],
    ['PROJECT_LIMIT EXPERIMENT_LIMIT_REACHED',
      'Both accounts share a project limit.', 'На оба аккаунта действует общий лимит проекта.'],
    ['WALLET_UNAVAILABLE WALLET_RECONCILIATION_REQUIRED',
      'The available balance needs verification.', 'Нужно сверить доступный остаток бюджета.'],
    ['TELEGRAM_HISTORY_INVALID TELEGRAM_OUTCOME_UNKNOWN TELEGRAM_LIMIT_UNKNOWN TELEGRAM_CAPACITY_UNKNOWN',
      'The remaining limit needs verification.', 'Пока не удалось подтвердить остаток лимита.'],
    ['NO_ACTIVE_PLAN', 'No eligible discussions in the active plan.', 'В действующем плане пока нет подходящих обсуждений.'],
    ['FLOOD_WAIT', 'Waiting for Telegram to allow another check.', 'Ждём, когда Telegram разрешит следующую проверку.'],
    ['ACCOUNT_CHANGED', 'The sender needs to be verified again.', 'Нужно заново проверить отправителя.'],
    ['JOIN_REQUIRED', 'Writing requires membership.', 'Чтобы писать, нужно вступить в сообщество.'],
    ['NO_WRITE_ACCESS NO_DISCUSSION', 'Posting is unavailable.', 'В этих обсуждениях нельзя писать.'],
    ['GROUP_UNAVAILABLE', 'No fresh, eligible group conversation was verified.', 'Не удалось подтвердить свежее обсуждение в подходящей группе.'],
    ['ACCESS_UNVERIFIED PRECHECK_FAILED', 'Access to discussions is unconfirmed.', 'Доступ к обсуждениям ещё не подтверждён.'],
    ['CADENCE', 'Waiting for the interval between messages.', 'Действует интервал между сообщениями.'],
    ['FORMAT_UNAVAILABLE', 'No eligible channel or group drafts.', 'Пока нет доступных черновиков для каналов или групп.'],
    ['ALREADY_HANDLED', 'These discussions are already covered.', 'Эти обсуждения уже обработаны.'],
    ['TARGET_STALE', 'Saved communities need a current source check.', 'Нужно подтвердить актуальность проверок найденных площадок.'],
    ['TARGET_CHANGED TARGET_UNVERIFIED TARGET_CONFLICT', 'The discussions need a fresh check.', 'Нужно заново проверить обсуждения.'],
    ['AUDIENCE_UNCONFIRMED', 'The audience match is unconfirmed.', 'Соответствие аудитории не подтверждено.'],
    ['RESTRICTED', 'Community restrictions apply.', 'Действуют ограничения сообщества.'],
    ['DRAFT_PENDING', 'Waiting for the next draft.', 'Ожидаем черновик.'],
    ['UNIQUE_TARGETS_EXHAUSTED', 'The current account covers all eligible discussions.',
      'Основной аккаунт охватывает все доступные обсуждения.'],
    ['NO_INCREMENT', 'Adding an account would give the same coverage.',
      'С двумя аккаунтами доступно столько же обсуждений.'],
    ['NO_FRESH_TARGETS', 'No discussions are currently verified for comparison.', 'Пока нет подтверждённых обсуждений для сравнения.'],
  ];
  // The observation mixes registry rows and per-sender checks. Never sum
  // these reasons or present them as unique available discussions.
  const targetReasons = {
    TARGET_STALE:['Source check expired or its time unconfirmed', 'Проверка площадки устарела или её время не подтверждено'],
    TARGET_UNVERIFIED:['Unverified community or post', 'Площадка или пост не подтверждены'],
    TARGET_CONFLICT:['Conflicting community data', 'Противоречивые данные площадки'],
    AUDIENCE_UNCONFIRMED:['Audience match unconfirmed', 'Аудитория не подтверждена'],
    NO_ACTIVE_PLAN:['No matching active plan', 'Нет действующего плана'],
    GROUP_UNAVAILABLE:['No eligible group conversation', 'Не подтверждено подходящее обсуждение группы'],
    RESTRICTED:['Community restrictions', 'Ограничения сообщества'],
    ALREADY_HANDLED:['Already covered', 'Уже обработано'],
    CADENCE:['Message interval', 'Интервал между сообщениями'],
    FORMAT_UNAVAILABLE:['Format unavailable', 'Формат недоступен'],
    ACCESS_UNVERIFIED:['Write access unconfirmed', 'Право писать не подтверждено'],
    TARGET_CHANGED:['Target changed', 'Цель изменилась'],
    NO_WRITE_ACCESS:['No write access', 'Нет права писать'],
    NO_DISCUSSION:['Discussion unavailable', 'Обсуждение недоступно'],
    JOIN_REQUIRED:['Membership required', 'Нужно вступить'],
    PRECHECK_FAILED:['Access check incomplete', 'Проверка доступа не завершена'],
    ACCOUNT_CHANGED:['Sender needs verification', 'Нужно проверить отправителя'],
    FLOOD_WAIT:['Telegram wait', 'Ожидание разрешения Telegram'],
  };
  function addTargetObservation(detail, observation) {
    if (!count(observation?.registry_rows)) return;
    const section = el('div', '', 'pool-target-observation');
    section.append(el('strong', tr('Current comparison', 'Текущий расчёт')));
    section.append(el('p', tr(`Registry records · ${observation.registry_rows}`,
      `Записей в реестре · ${observation.registry_rows}`)));
    const reasons = el('dl', '', 'pool-limits');
    for (const [code, labels] of Object.entries(targetReasons)) {
      const n = observation.reasons?.[code];
      if (!count(n) || !n) continue;
      const row = el('div');
      row.append(el('dt', tr(...labels)), el('dd', String(n)));
      reasons.append(row);
    }
    if (reasons.children.length) {
      section.append(el('p', tr('Reasons from community and sender checks may overlap.',
        'Причины по площадкам и проверкам отправителей могут пересекаться.')), reasons);
    }
    detail.append(section);
  }
  const previousSearchReasons = {
    PENDING:['Previous action still open', 'Ожидали решения по предыдущему действию'],
    GROUP_DRAFT_AVAILABLE:['Group draft for preview only', 'Можно подготовить групповой черновик для просмотра'],
    GROUP_DRAFT_PENDING:['Groups with an open draft', 'Группы с черновиком на рассмотрении'],
    SENDER_UNAVAILABLE:['Format unavailable to sender', 'Формат недоступен отправителю'],
    PRECHECK_FAILED:['Access check incomplete', 'Проверка доступа не завершена'],
    ACCESS_UNVERIFIED:['Write access unconfirmed', 'Право писать не подтверждено'],
    TARGET_UNVERIFIED:['Unverified community or post', 'Площадка или пост не подтверждены'],
    NO_DISCUSSION:['Discussion unavailable', 'Обсуждение недоступно'],
    JOIN_REQUIRED:['Membership required', 'Нужно вступить'],
    NO_WRITE_ACCESS:['No write access', 'Нет права писать'],
    AUDIENCE_UNCONFIRMED:['Audience match unconfirmed', 'Аудитория не подтверждена'],
    POLICY_BLOCKED:['Community rules', 'Ограничения сообщества'],
    PLAN_BLOCKED:['Plan restrictions', 'Ограничения плана'],
    ACTION_NOT_ALLOWED:['Format not allowed', 'Формат не разрешён'],
    PROCESSED:['Already processed', 'Уже обработано'],
    NOT_IN_PLAN:['Outside the plan', 'Не вошло в план'],
  };
  function addPreviousSearch(detail, search) {
    if (!count(search?.total) || !count(search.eligible) || search.eligible > search.total) return;
    const section = el('div', '', 'pool-search');
    const when = Number.isFinite(Date.parse(search.checked_at)) ? ' · ' + time(search.checked_at) : '';
    section.append(el('strong', tr('Previous search · Current sender', 'Прошлый поиск · Основной аккаунт')));
    const groupDrafts = ['GROUP_DRAFT_AVAILABLE', 'GROUP_DRAFT_PENDING'].some(code =>
      count(search.reasons?.[code]) && search.reasons[code] > 0 && search.reasons[code] <= search.total);
    const summary = groupDrafts
      ? tr(`Eligible with an assigned sender · ${search.eligible} of ${search.total}`,
        `Цели с подходящим отправителем · ${search.eligible} из ${search.total}`)
      : tr(`Eligible for drafts · ${search.eligible} of ${search.total}`,
        `Подошло для черновиков · ${search.eligible} из ${search.total}`);
    section.append(el('p', summary + when));
    const reasons = el('dl', '', 'pool-limits');
    for (const [code, labels] of Object.entries(previousSearchReasons)) {
      const n = search.reasons?.[code];
      if (!count(n) || !n || n > search.total) continue;
      const row = el('div');
      row.append(el('dt',tr(...labels)),el('dd',String(n)));
      reasons.append(row);
    }
    if (reasons.children.length) section.append(reasons);
    if (search.partial === true) section.append(el('p', tr('Reasons available for some targets only.',
      'Причины известны только для части целей.')));
    detail.append(section);
  }

  function comparison(plan) {
    const numbers = el('dl', '', 'pool-comparison');
    for (const [label, value, plus] of [[tr('1 account', '1 аккаунт'), plan.one], [tr('2 accounts', '2 аккаунта'), plan.two],
      [tr('Gain', 'Прирост'), plan.extra, true]]) {
      const cell = el('div');
      const display = count(value) ? (plus && value > 0 ? '+' : '') + value : '—';
      cell.append(el('dt', label), el('dd', display));
      numbers.append(cell);
    }
    return numbers;
  }

  function addLastAssignment(section, last) {
    if (!count(last?.one) || !count(last.two) || !count(last.extra) || last.extra < 1 ||
        last.two - last.one !== last.extra || !count(last.assigned_targets) || !last.assigned_targets ||
        !Number.isFinite(Date.parse(last.checked_at))) return;
    const record = el('details', '', 'pool-last-assignment');
    record.append(el('summary', [tr('Last assignment', 'Последнее назначение'), handle(last.candidate),
      tr(`Gain +${last.extra}`, `Прирост +${last.extra}`)].filter(Boolean).join(' · ')));
    record.append(el('p', time(last.checked_at) + ' · ' + tr('Discussions assigned · ', 'Назначено обсуждений · ') + last.assigned_targets));
    record.append(comparison(last));
    section.append(record);
  }

  function addDrafts(section, plan, assigned) {
    const displayed = new Set();
    function append(parent, drafts) {
      for (const draft of Array.isArray(drafts) ? drafts : []) {
        if (!draft || typeof draft.text !== 'string' || !draft.text.trim()) continue;
        const author = handle(draft.author);
        const community = typeof draft.community === 'string' ? draft.community : '';
        const key = JSON.stringify([author, community, draft.text]);
        if (displayed.has(key)) continue;
        displayed.add(key);
        const item = el('details', '', 'pool-draft');
        const stamp = Number.isFinite(Date.parse(draft.created_at)) ? time(draft.created_at) : '';
        item.append(el('summary', [tr('Draft', 'Черновик'), author, community, stamp].filter(Boolean).join(' · ')),
          el('p', draft.text));
        parent.append(item);
      }
    }
    if (assigned) {
      section.append(el('strong', tr('Discussions assigned to the second account · ', 'Обсуждений у второго аккаунта · ') + plan.assigned_targets));
      append(section, plan.drafts);
    } else addLastAssignment(section, plan.last_assignment);
    if (Array.isArray(plan.history) && plan.history.length) {
      const history = el('details', '', 'pool-history');
      history.append(el('summary', tr('Previous drafts · View only', 'Прошлые черновики · Только просмотр')));
      append(history, plan.history.slice(0,5));
      if (history.children.length > 1) section.append(history);
    }
  }

  function renderAllocation(plan) {
    const expires = Date.parse(plan.valid_until);
    const stale = (Number.isFinite(expires) && expires <= Date.now()) ||
      (plan.status === 'ASSIGNED' && (!plan.enabled || !count(plan.assigned_targets) || !plan.assigned_targets || !Number.isFinite(expires)));
    const state = stale ? 'NEED_DATA' : plan.status;
    const assigned = state === 'ASSIGNED';
    const reasons = new Set(stale ? ['STALE'] : (Array.isArray(plan.reasons) ? plan.reasons : [])
      .filter(code => typeof code === 'string').map(code => code.toUpperCase()));
    const section = el('section', '', 'pool-plan');
    section.setAttribute('aria-labelledby', 'pool-plan-heading');
    const title = el('h3', tr(...decisionTitles[state]));
    title.id = 'pool-plan-heading';
    title.tabIndex = -1;
    section.append(title);
    const currentHandle = handle(plan.current), second = handle(plan.candidate);
    const senders = [];
    if (currentHandle) senders.push(tr('Current ', 'Основной ') + currentHandle);
    if (!stale && second) senders.push((assigned ? tr('Assigned ', 'Назначен ') : tr('Candidate ', 'Кандидат ')) + second);
    if (senders.length) section.append(el('p', senders.join(' · '), 'pool-meta'));
    if (!stale && (count(plan.one) || count(plan.two))) {
      section.append(el('p', tr('Discussions available for drafts over the next 24 hours',
        'Доступные обсуждения на ближайшие 24 часа'), 'pool-label'));
      section.append(comparison(plan));
    }
    const reason = explanations.find(([codes]) => codes.split(' ').some(code => reasons.has(code)));
    if (reason) section.append(el('p', tr(reason[1], reason[2])));
    if (!stale && (reasons.has('DRAFT_CAPACITY_ONLY') || reasons.has('TELEGRAM_TARIFF_INCOMPLETE'))) {
      section.append(el('p', tr('Full placement price unknown. The comparison covers drafts only.',
        'Полная цена размещения пока неизвестна.')));
    }
    const detail = el('details');
    detail.append(el('summary', tr('How this was calculated', 'Как считали')));
    detail.append(el('p', tr('We count channel discussions and groups with verified writing access. A reply and a standalone message in one group count once.',
      'Учитываем обсуждения каналов и группы с подтверждённым доступом. Ответ и отдельное сообщение в одной группе считаем один раз.')));
    const stats = el('dl', '', 'pool-limits');
    const add = (label, value) => {
      const row = el('div');
      row.append(el('dt',label), el('dd',value));
      stats.append(row);
    };
    if (!stale) {
      if (count(plan.unique_targets)) add(tr('Discussions considered', 'Обсуждений для сравнения'), String(plan.unique_targets));
      if (count(plan.project_remaining)) add(tr('Project limit left', 'Остаток лимита проекта'), String(plan.project_remaining));
      if (count(plan.budget_limit)) add(tr('Budget limit in placements', 'Лимит по бюджету в размещениях'), String(plan.budget_limit));
    }
    if (Number.isFinite(Date.parse(plan.checked_at))) add(tr('Checked', 'Проверено'), time(plan.checked_at));
    if (Number.isFinite(expires)) add(tr('Valid until', 'Действует до'), time(plan.valid_until));
    if (stats.children.length) detail.append(stats);
    if (!stale) addTargetObservation(detail, plan.target_observation);
    addPreviousSearch(detail, plan.last_search);
    section.append(detail);
    addDrafts(section, plan, assigned);
    const control = button(plan.enabled ? tr('Turn off auto-selection', 'Отключить автоподбор')
      : tr('Enable auto-selection', 'Включить автоподбор'), () => {
      if (control.isConnected && allocation === plan) send('/allocation', {enabled:!plan.enabled});
    }, !plan.enabled);
    control.classList.add('pool-toggle');
    control.setAttribute('aria-describedby', 'telegram-pool-scope');
    section.append(control);
    body.append(section);
    if (!stale && Number.isFinite(expires) && expires - Date.now() <= 86400000) {
      expiryTimer = setTimeout(() => {
        if (current() && dialog.open && section.isConnected && allocation === plan) renderList();
      }, Math.max(1, expires - Date.now() + 1));
    }
    return assigned ? second.toLowerCase() : '';
  }

  function scopeDescription(plan) {
    if (!plan) return registrationScope();
    if (plan.enabled) return tr(
      'Auto-selection on · Channel and group drafts only. The second account cannot join groups, send messages or change its profile.',
      'Автоподбор включён для черновиков в каналах и группах. Второй аккаунт не вступает в группы, не отправляет сообщения и не меняет профиль.');
    return tr(
      'The next scheduled check can assign a second account to channel and group drafts if needed. The second account cannot join groups, send messages or change its profile.',
      'При следующей проверке автоподбор оценит доступ к каналам и группам и при необходимости подключит второй аккаунт к черновикам. Второй аккаунт не вступает в группы, не отправляет сообщения и не меняет профиль.');
  }
  function renderList() {
    clearBody();
    $('telegram-pool-scope').textContent = scopeDescription(allocation);
    const assigned = allocation ? renderAllocation(allocation) : '';
    if (!accounts.length) body.append(el('p', tr('No accounts added here yet.', 'Здесь пока нет добавленных аккаунтов.')));
    for (const row of accounts) {
      const card = el('article');
      card.toggleAttribute('data-connected', active(row));
      const label = active(row) && handle(row.username) ? handle(row.username) + ' · ' : '';
      const drafting = assigned && active(row) && handle(row.username).toLowerCase() === assigned;
      card.append(el('strong', label + masked(row)),
        el('p', drafting ? tr('Assigned to drafts only', 'Назначен только для черновиков') : status(row)));
      if (Date.parse(row.retry_after) > Date.now()) {
        card.append(el('p', tr('Try again after ', 'Можно повторить после ') + time(row.retry_after)));
      } else if (challenge(row) && !expired(row)) {
        card.append(button(tr('Continue sign-in', 'Продолжить вход'), () => showInput(row)));
      } else if (['PENDING','RETRY_REQUIRED','EXPIRED'].includes(row.status)
        || (expired(row) && (challenge(row) || row.status === 'STARTING'))) {
        card.append(button(tr('Request code', 'Запросить код'), () => send('/' + row.id + '/start', {
          expected_revision:row.revision, idempotency_key:idempotencyKey(),
        })));
      }
      body.append(card);
    }
    const actions = el('div', '', 'pool-actions');
    actions.append(button(tr('Add Telegram', 'Добавить Telegram'), () => showInput(), true), refreshButton());
    body.append(actions);
  }
  function refreshButton() {
    return button(tr('Refresh list', 'Обновить список'), () => send());
  }
  function showInput(row) {
    clearBody(row?.error_code ? message(row.error_code) : '', Boolean(row?.error_code));
    const password = row?.status === 'PASSWORD_REQUIRED';
    const kind = !row ? 'phone' : password ? 'password' : 'code';
    const form = el('form'), input = el('input');
    // An unnamed field cannot enter a URL, even if a native submit occurs.
    form.method = 'dialog';
    form.autocomplete = 'off';
    input.id = 'telegram-pool-' + kind;
    input.required = true;
    input.type = password ? 'password' : row ? 'text' : 'tel';
    input.inputMode = password ? 'text' : row ? 'numeric' : 'tel';
    input.maxLength = password ? 256 : row ? 10 : 32;
    input.autocomplete = kind === 'code' ? 'one-time-code' : 'off';
    input.spellcheck = false;
    input.autocapitalize = 'none';
    const label = el('label', !row ? tr('Phone with country code', 'Телефон с кодом страны')
      : password ? tr('Telegram two-step verification password', 'Пароль двухэтапной аутентификации Telegram')
      : tr('Code from Telegram or SMS', 'Код из Telegram или СМС'));
    label.append(input);
    if (row) form.append(el('strong', masked(row)));
    else input.placeholder = '+…';
    const help = el('p', !row
      ? tr('Use an existing account you own. Partizan will keep a separate Telegram session for it.',
        'Укажите свой действующий аккаунт. Partizan сохранит для него отдельную сессию Telegram.')
      : tr('Enter it here only. Never share it in chat.', 'Введите только в этом окне. Не отправляйте в чат.'));
    help.id = 'telegram-pool-help';
    input.setAttribute('aria-describedby', help.id);
    const submit = el('button', !row ? tr('Request code', 'Запросить код')
      : password ? tr('Sign in', 'Войти') : tr('Verify code', 'Подтвердить код'), 'button');
    submit.type = 'submit';
    const actions = el('div', '', 'pool-actions');
    actions.append(submit, button(tr('Back to list', 'К списку'), renderList));
    form.append(label, help, actions);
    form.addEventListener('submit', event => {
      event.preventDefault();
      if (request || !form.isConnected || !current() || !dialog.open) return;
      const value = !row ? input.value.replace(/[ ()-]/g, '') : input.value;
      if ((!row && !/^\+[1-9]\d{6,14}$/.test(value)) || (kind === 'code' && !/^\d{3,10}$/.test(value)) || !value) {
        notice.textContent = !row ? tr('Start with + and include the country code.', 'Начните с + и укажите код страны.')
          : password ? tr('Enter your Telegram password.', 'Введите пароль Telegram.') : tr('Enter the digits of the code.', 'Введите цифры кода.');
        notice.hidden = false;
        notice.toggleAttribute('data-error', true);
        input.focus();
        return;
      }
      input.value = '';
      if (!row) send('/start', {phone:value, idempotency_key:idempotencyKey()});
      else send('/' + row.id + '/verify-' + kind, {
        expected_revision:row.revision, attempt_id:row.attempt_id, [kind]:value,
      });
    });
    body.append(form);
    input.focus();
  }

  async function send(path = '', payload) {
    if (request || !current() || !dialog.open) return;
    const controller = new AbortController();
    request = controller;
    const timeout = setTimeout(() => controller.abort(), 45000);
    const changingPlan = path === '/allocation';
    clearBody(changingPlan ? tr('Updating auto-selection…', 'Обновляем автоподбор…')
      : payload ? tr('Contacting Telegram…', 'Связываемся с Telegram…') : tr('Loading accounts…', 'Загружаем аккаунты…'));
    try {
      const response = await fetch('/customer/workspace/' + encodeURIComponent(scope.project) + '/telegram-pool' + path, {
        method:payload ? 'POST' : 'GET', mode:'same-origin', credentials:'same-origin', cache:'no-store',
        redirect:'error', signal:controller.signal,
        headers:{'X-Partizan-Workspace-Pool':'1', 'Content-Type':'application/json', Accept:'application/json',
          ...(!payload ? {'X-Partizan-Pool-Allocation':'1'} : {})},
        body:payload ? JSON.stringify(payload) : undefined,
      });
      const result = await response.json();
      if (request !== controller || !current() || !dialog.open) return;
      if (!response.ok) {
        if ([401,403,404].includes(response.status)) {
          scope = null;
          accounts = [];
          allocation = null;
          entry.hidden = true;
          clearBody(tr('Access unavailable. Reload the workspace.', 'Нет доступа. Обновите страницу кабинета.'), true);
          return;
        }
        const delay = result?.detail?.retry_after;
        const when = Number.isSafeInteger(delay) && delay > 0 && delay < 31536000
          ? tr(' Try again after ', ' Можно повторить после ') + time(Date.now() + delay * 1000) : '';
        clearBody((changingPlan ? allocationError()
          : message(result?.detail?.code)) + when, true);
        body.append(refreshButton());
      } else if ((!payload || changingPlan) && Array.isArray(result?.accounts) && result.accounts.every(valid)) {
        accounts = result.accounts;
        const plan = result.allocation;
        allocation = plan?.draft_only === true && typeof plan.enabled === 'boolean' &&
          Object.hasOwn(decisionTitles, plan.status) ? plan : null;
        if (changingPlan && allocation?.enabled !== payload.enabled) throw new Error();
        renderList();
        if (changingPlan) body.querySelector('#pool-plan-heading')?.focus();
      } else if (payload && !changingPlan && valid(result)) {
        accounts = [result, ...accounts.filter(item => item.id !== result.id)];
        if (challenge(result) && !expired(result) && !(Date.parse(result.retry_after) > Date.now())) showInput(result);
        else if (allocation && active(result)) {
          request = null;
          return send();
        } else renderList();
      } else {
        throw new Error();
      }
    } catch {
      if (request !== controller || !current() || !dialog.open) return;
      clearBody(changingPlan ? allocationError() : message(), true);
      body.append(refreshButton());
    } finally {
      clearTimeout(timeout);
      if (request === controller) request = null;
    }
  }

  entry.addEventListener('click', () => {
    if (!current() || dialog.open) return;
    $('telegram-pool-title').textContent = tr('Account pool', 'Пул аккаунтов');
    $('telegram-pool-scope').textContent = tr('Your current sender stays connected.', 'Основной отправитель остаётся подключённым.');
    exit.setAttribute('aria-label', tr('Close', 'Закрыть'));
    dialog.showModal();
    send();
  });
  exit.addEventListener('click', close);
  dialog.addEventListener('cancel', event => {event.preventDefault(); close();});
  dialog.addEventListener('close', () => { if (!dialog.open) close(); });
  window.addEventListener('partizan:workspace-snapshot', ({detail}) => {
    const data = detail?.data, id = detail?.projectId;
    if (scope && !current()) reset();
    if (!id || id !== project() || data?.project?.project_id !== id) return;
    if (data.telegram_pool_available !== true || !data.account?.account_id) return reset();
    if (scope?.project !== id || scope?.owner !== data.account.account_id) reset();
    scope = {project:id, owner:data.account.account_id};
    entry.hidden = false;
  });
  window.addEventListener('partizan:workspace-loading', ({detail}) => {
    if (!detail?.refreshing || detail.projectId !== scope?.project || !current()) reset();
  });
  window.addEventListener('partizan:workspace-refresh-failed', ({detail}) => {
    if (detail?.accessLost || !current()) reset();
  });
  window.addEventListener('pagehide', reset);
  for (const event of ['partizan:languagechange','hashchange','popstate']) window.addEventListener(event, close);
  $('project-switcher')?.addEventListener('change', reset, true);
  $('logout-button')?.addEventListener('click', reset, true);
  new MutationObserver(() => {
    if (scope && workspace.classList.contains('hidden')) reset();
  }).observe(workspace, {attributes:true, attributeFilter:['class']});
  window.dispatchEvent(new CustomEvent('partizan:workspace-snapshot-request'));
})();
