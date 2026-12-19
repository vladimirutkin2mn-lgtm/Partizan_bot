/* Owner-scoped enrollment only. No channel connection, assignment or automation changes. */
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
  let scope = null, request = null, accounts = [];

  function current() {
    const urlProject = new URLSearchParams(location.search).get('project');
    return scope && scope.project === project() && (!urlProject || urlProject === scope.project)
      && !entry.hidden && !workspace.classList.contains('hidden');
  }
  function clearBody(message = '', error = false) {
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
  function renderList() {
    clearBody();
    if (!accounts.length) body.append(el('p', tr('No accounts added here yet.', 'Здесь пока нет добавленных аккаунтов.')));
    for (const row of accounts) {
      const card = el('article');
      card.toggleAttribute('data-connected', active(row));
      const handle = active(row) && /^[a-zA-Z][a-zA-Z0-9_]{0,63}$/.test(row.username || '') ? '@' + row.username + ' · ' : '';
      card.append(el('strong', handle + masked(row)), el('p', status(row)));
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
    clearBody(payload ? tr('Contacting Telegram…', 'Связываемся с Telegram…') : tr('Loading accounts…', 'Загружаем аккаунты…'));
    try {
      const response = await fetch('/customer/workspace/' + encodeURIComponent(scope.project) + '/telegram-pool' + path, {
        method:payload ? 'POST' : 'GET', mode:'same-origin', credentials:'same-origin', cache:'no-store',
        redirect:'error', signal:controller.signal,
        headers:{'X-Partizan-Workspace-Pool':'1', 'Content-Type':'application/json', Accept:'application/json'},
        body:payload ? JSON.stringify(payload) : undefined,
      });
      const result = await response.json();
      if (request !== controller || !current() || !dialog.open) return;
      if (!response.ok) {
        if ([401,403,404].includes(response.status)) {
          scope = null;
          accounts = [];
          entry.hidden = true;
          clearBody(tr('Access unavailable. Reload the workspace.', 'Нет доступа. Обновите страницу кабинета.'), true);
          return;
        }
        const delay = result?.detail?.retry_after;
        const when = Number.isSafeInteger(delay) && delay > 0 && delay < 31536000
          ? tr(' Try again after ', ' Можно повторить после ') + time(Date.now() + delay * 1000) : '';
        clearBody(message(result?.detail?.code) + when, true);
        body.append(refreshButton());
      } else if (!payload && Array.isArray(result?.accounts) && result.accounts.every(valid)) {
        accounts = result.accounts;
        renderList();
      } else if (payload && valid(result)) {
        accounts = [result, ...accounts.filter(item => item.id !== result.id)];
        if (challenge(result) && !expired(result) && !(Date.parse(result.retry_after) > Date.now())) showInput(result);
        else renderList();
      } else {
        throw new Error();
      }
    } catch {
      if (request !== controller || !current() || !dialog.open) return;
      clearBody(message(), true);
      body.append(refreshButton());
    } finally {
      clearTimeout(timeout);
      if (request === controller) request = null;
    }
  }

  entry.addEventListener('click', () => {
    if (!current() || dialog.open) return;
    $('telegram-pool-title').textContent = tr('Account pool', 'Пул аккаунтов');
    $('telegram-pool-scope').textContent = tr(
      'Your current sender stays connected. New accounts remain unassigned. Joining groups and sending messages stay off for them.',
      'Текущий отправитель останется подключённым. Новый аккаунт останется в пуле без назначения проекту, вступлений и отправки сообщений.');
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
