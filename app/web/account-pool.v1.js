/* Operator-only Telegram intake: no automatic sign-in, provisioning or execution. */
(() => {
  'use strict';
  const $ = id => document.getElementById('account-pool-' + id);
  const dialog = document.getElementById('account-pool');
  const trigger = document.getElementById('open-account-pool');
  const close = document.getElementById('close-account-pool');
  if (!dialog || !trigger || trigger.hidden) return;

  const base = '/v1/operator/pool';
  const content = $('content'), notice = $('notice'), state = $('state');
  const text = $('text'), file = $('file'), application = $('application'), role = $('role');
  const code = $('code'), password = $('password');
  const roles = {SEARCH:'Поиск', PUBLISH:'Публикация'};
  const labels = {
    NEW:'Новая заявка', DUPLICATE:'Дубликат', ERROR:'Ошибка строки',
    PENDING:'Ожидает входа', STARTING:'Запрос кода', CODE_REQUIRED:'Ожидает код',
    VERIFYING_CODE:'Проверка кода', PASSWORD_REQUIRED:'Ожидает пароль 2FA',
    VERIFYING_PASSWORD:'Проверка пароля 2FA', AUTHORIZED:'Вход подтверждён',
    EXPIRED:'Срок попытки истёк', RETRY_REQUIRED:'Требуется новый вход',
    BLOCKED:'Заблокировано', IDENTITY_CONFLICT:'Несовпадение идентичности',
    RECONCILIATION_REQUIRED:'Требуется сверка входа',
    ACTIVE:'Сессия проверена', CHECKING:'Проверка сессии', REVOKED:'Сессия отозвана',
    QUARANTINED:'Карантин', CHECK_REQUIRED:'Требуется проверка', NEEDS_SETUP:'Требуется настройка',
  };
  const messages = {
    INVALID_PHONE:'Номер не распознан.', INVALID_LABEL:'Недопустимая метка.',
    INVALID_ROW:'Недопустимый формат строки.', INVALID_COLUMNS:'Недопустимые колонки.',
    INVALID_FORMAT:'Недопустимый формат строки.', TOO_MANY_COLUMNS:'Недопустимые колонки.',
    INVALID_CSV:'Не удалось прочитать строку CSV.', APPLICATION_CONFLICT:'Для этой роли уже выбрано другое приложение.',
    ALREADY_IMPORTED:'Такая заявка уже существует.', IMPORT_INVALID_ROWS:'Исправьте ошибки в списке перед импортом.',
    PHONE_REQUIRED:'Номер не указан.', EMPTY_PHONE:'Номер не указан.',
    DUPLICATE_IN_FILE:'Этот номер уже есть в списке.',
    INVALID_CODE:'Код не принят. Проверьте актуальное состояние попытки.',
    CODE_INVALID:'Код не принят. Проверьте актуальное состояние попытки.',
    INVALID_PASSWORD:'Пароль не принят. Проверьте актуальное состояние попытки.',
    PASSWORD_INVALID:'Пароль не принят. Проверьте актуальное состояние попытки.',
    ATTEMPT_EXPIRED:'Срок попытки истёк. Проверьте состояние заявки.',
    CODE_EXPIRED:'Срок попытки истёк. Проверьте состояние заявки.',
    COOLDOWN:'Повторная операция временно недоступна.', RATE_LIMITED:'Достигнут лимит повторов. Дождитесь разрешённого срока.',
    RECONCILIATION_REQUIRED:'Вход не подтверждён. Требуется ручная сверка, новый вход пока запрещён.',
    SESSION_REVOKED:'Сессия отозвана.', PHONE_BLOCKED:'Аккаунт недоступен.',
    PHONE_INVALID:'Номер не принят Telegram.', PROVIDER_UNAVAILABLE:'Подтверждение недоступно. Проверьте состояние заявки.',
    FLOOD_WAIT:'Повторная операция временно недоступна.',
    LIVE_LOGIN_DISABLED:'Подтверждение входа временно недоступно.',
    PHONE_LOGIN_IN_PROGRESS:'Для этого номера уже идёт вход другой роли. Дождитесь завершения или ручной сверки.',
    APPLICATION_CHANGED:'Конфигурация приложения изменилась. Требуется проверка оператором.',
    IDENTITY_CONFLICT:'Подтверждённая идентичность не соответствует ожидаемой.',
    IDENTITY_MISMATCH:'Подтверждённая идентичность не соответствует ожидаемой.',
    PHONE_MISMATCH:'Подтверждённый номер не соответствует заявке.',
    LEGACY_IDENTITY:'Аккаунту требуется ручная проверка совместимости.',
    ROLE_CONFLICT:'Для этой роли уже существует сессия.',
  };
  const startable = new Set(['PENDING','EXPIRED','RETRY_REQUIRED']);
  const activeAttempts = new Set(['STARTING','CODE_REQUIRED','PASSWORD_REQUIRED','VERIFYING_CODE','VERIFYING_PASSWORD']);
  const recheckable = new Set(['ACTIVE','CHECK_REQUIRED']);
  const maxText = 65536;
  let opened = false, authorized = false, live = false, pending = null, generation = 0, controller = null;
  let applications = [], intakes = [], sessions = [], selected = null, preview = null, draft = null;
  let timer = null, fileReadToken = 0;
  const startKeys = new Map(), retryUntil = new Map();
  const node = (tag, value, className) => {
    const result = document.createElement(tag);
    if (value != null) result.textContent = value;
    if (className) result.className = className;
    return result;
  };
  const safeCount = value => Number.isSafeInteger(value) && value >= 0 ? value : null;
  const validId = value => typeof value === 'string' && /^[a-zA-Z0-9._:-]{1,128}$/.test(value) ? value : null;
  const safeName = value => typeof value === 'string' && /^[\p{L}\p{N}_. -]{1,64}$/u.test(value)
    && !/\d{7,}/.test(value) ? value : null;
  // Render only a genuine masked value. Never echo raw provider identifiers or input rows.
  const phoneMask = value => typeof value === 'string' && value.length <= 40
    && /^[+\d*•●×…(). -]+$/.test(value) && /[*•●×…]/.test(value)
    && value.replace(/\D/g,'').length <= 7 ? value : '••••';
  const statusLabel = value => labels[value] || 'Статус требует проверки';
  const date = value => typeof value === 'string' && Number.isFinite(Date.parse(value)) ? Date.parse(value) : null;
  const formatDate = time => time == null ? '' : new Date(time).toLocaleString('ru-RU',{dateStyle:'short',timeStyle:'short',timeZone:'UTC'}) + ' UTC';
  const expiry = row => date(row?.attempt_expires_at) ?? date(row?.expires_at);
  const cooldown = row => {
    const value = Math.max(date(row?.cooldown_until) ?? 0,date(row?.retry_after) ?? 0,
      retryUntil.get('i:'+row?.id) ?? 0,retryUntil.get('s:'+row?.sessionId) ?? 0,
      recheckable.has(row?.status) && date(row?.check_started_at)!=null ? date(row.check_started_at)+60000 : 0);
    return value || null;
  };
  const coolingDown = row => (cooldown(row) ?? 0) > Date.now();
  const expired = row => expiry(row) != null && expiry(row) <= Date.now();
  const expiredAttempt = row => row && activeAttempts.has(row.status) && (expiry(row)==null || expired(row));
  // Match server-side CHECKING lease and per-session recheck cooldown. The server still enforces them.
  const checkLeaseEnd = row => date(row?.check_started_at) == null ? null : date(row.check_started_at)+120000;
  const staleCheck = row => row?.status==='CHECKING' && (checkLeaseEnd(row)==null || checkLeaseEnd(row)<=Date.now());
  const mappedMessage = value => typeof value==='string' && Object.hasOwn(messages,value.toUpperCase()) ? messages[value.toUpperCase()] : '';
  const newKey = () => window.crypto.randomUUID?.() ??
    Array.from(window.crypto.getRandomValues(new Uint8Array(16)), x=>x.toString(16).padStart(2,'0')).join('');
  const entity = row => {
    if (!row || typeof row !== 'object') return null;
    return {
      id:validId(row.intake_id || row.id), sessionId:validId(row.session_id || row.id),
      attemptId:validId(row.attempt_id), revision:safeCount(row.revision),
      phone:phoneMask(row.phone_mask), label:safeName(row.label),
      application:safeName(row.application), role:Object.hasOwn(roles,row.role) ? row.role : null,
      accountStatus:row.account_status==='NEEDS_SETUP' ? row.account_status : null,
      applicationCurrent:row.application_current !== false,
      errorMessage:mappedMessage(row.error_code),
      status:typeof row.status === 'string' && Object.hasOwn(labels,row.status) ? row.status : '',
      attempt_expires_at:date(row.attempt_expires_at) == null ? null : row.attempt_expires_at,
      expires_at:date(row.expires_at) == null ? null : row.expires_at,
      cooldown_until:date(row.cooldown_until) == null ? null : row.cooldown_until,
      retry_after:date(row.retry_after) == null ? null : row.retry_after,
      check_started_at:date(row.check_started_at) == null ? null : row.check_started_at,
    };
  };
  function alert(message = '', error = false) {
    notice.hidden = !message;
    notice.textContent = message;
    notice.toggleAttribute('data-error', error);
  }
  function clearSecrets() { ++fileReadToken; text.value = ''; file.value = ''; code.value = ''; password.value = ''; }
  function clearDraft() {
    draft = null; preview = null;
    $('preview-result').hidden = true;
    $('preview-summary').textContent = '';
    $('preview-rows').replaceChildren();
    $('import-form').hidden = false;
    ++fileReadToken; text.value = ''; file.value = '';
  }
  function clearProtected() {
    authorized = false; live = false; applications = []; intakes = []; sessions = []; selected = null;
    startKeys.clear(); retryUntil.clear();
    clearSecrets(); clearDraft();
    application.replaceChildren(); role.replaceChildren();
    $('intakes').replaceChildren(); $('sessions').replaceChildren();
    $('login').hidden = true; $('login-title').textContent = ''; $('login-state').textContent = '';
    $('code-form').hidden = true; $('password-form').hidden = true; $('start').hidden = true;
    content.hidden = true;
  }
  function cancelRequests() {
    ++generation; controller?.abort(); controller = null; pending = null;
    if (timer != null) window.clearTimeout(timer);
    timer = null;
  }
  function updateRole(preferred = role.value) {
    const app = applications.find(x => x.name === application.value);
    role.replaceChildren();
    for (const r of (app?.roles || [])) role.append(new Option(roles[r],r));
    if (app?.roles.includes(preferred)) role.value = preferred;
  }
  function renderApps() {
    const prevApp = application.value, prevRole = role.value;
    application.replaceChildren();
    for (const app of applications) application.append(new Option(app.name,app.name));
    if (applications.some(app=>app.name===prevApp)) application.value = prevApp;
    updateRole(prevRole);
  }
  function currentIntake() { return intakes.find(row=>row.id === selected) || null; }
  function startAllowed(row) {
    return row && row.applicationCurrent && live && row.id && row.revision != null && !preview &&
      ((startable.has(row.status) && !coolingDown(row)) || expiredAttempt(row));
  }
  function verifyAllowed(row, wanted) {
    return row && row.applicationCurrent && live && !preview && row.id && row.attemptId && row.revision != null && row.status === wanted
      && expiry(row)!=null && !expired(row) && !coolingDown(row);
  }
  function recheckAllowed(row) {
    return row && row.applicationCurrent && live && !preview && row.sessionId && row.revision != null &&
      ((recheckable.has(row.status) && !coolingDown(row)) || staleCheck(row));
  }
  function updateControls() {
    dialog.setAttribute('aria-busy',String(Boolean(pending)));
    content.hidden = !authorized;
    state.textContent = pending ? 'Обновление…' : authorized
      ? (live ? 'Подключение доступно · только по команде оператора' : 'Доступен только импорт. Подтверждение входа выключено.')
      : 'Данные недоступны';
    $('refresh').disabled = Boolean(pending);
    const disabled = !authorized || Boolean(pending);
    content.querySelectorAll('button,input,textarea,select').forEach(el => { el.disabled = disabled; });
    if (!disabled) {
      application.disabled = role.disabled = text.disabled = file.disabled = applications.length===0;
      $('preview').disabled = !applications.length || !application.value || !role.value || Boolean(preview);
      $('confirm').disabled = !draft || !preview || preview.newCount <= 0 || preview.errorCount > 0;
      const row = currentIntake();
      $('start').disabled = !startAllowed(row);
      $('code-form').querySelector('button').disabled = code.disabled = !verifyAllowed(row,'CODE_REQUIRED');
      $('password-form').querySelector('button').disabled = password.disabled = !verifyAllowed(row,'PASSWORD_REQUIRED');
      if (!live || preview) $('sessions').querySelectorAll('button').forEach(button=>{button.disabled=true;});
      if (preview) $('intakes').querySelectorAll('button').forEach(button=>{button.disabled=true;});
    }
  }
  function scheduleBoundaries() {
    if (timer != null) window.clearTimeout(timer);
    timer = null;
    const times = [...intakes,...sessions].flatMap(row=>[expiry(row),cooldown(row),checkLeaseEnd(row)]).filter(t=>t != null && t > Date.now());
    if (opened && times.length) timer = window.setTimeout(()=> {
      if (!opened) return;
      renderLists(); updateControls(); scheduleBoundaries();
    }, Math.min(2147483000,Math.max(1,Math.min(...times)-Date.now()+25)));
  }
  function tone(status) {
    return ['ERROR','BLOCKED','IDENTITY_CONFLICT','REVOKED','QUARANTINED','RECONCILIATION_REQUIRED'].includes(status) ? 'error'
      : ['AUTHORIZED','ACTIVE','NEW'].includes(status) ? 'ok' : 'warn';
  }
  function rowCard(row, opts = {}) {
    const card = node('div',null,'account-pool-row');
    const main = node('div');
    main.append(node('strong', (opts.number != null ? 'Строка ' + opts.number + ' · ' : '') + row.phone));
    if (row.label) main.append(node('small',row.label));
    let details = [row.application, roles[row.role]].filter(Boolean).join(' · ');
    if (row.accountStatus === 'NEEDS_SETUP') details += ' · Профиль требует настройки';
    if (!row.applicationCurrent) details += ' · Конфигурация приложения изменилась';
    const reason = opts.error || row.errorMessage;
    if (reason) details = details ? details + ' · ' + reason : reason;
    if (details) main.append(node('small',details));
    const badge = node('span',statusLabel(row.status));
    badge.dataset.state = tone(row.status);
    card.append(main,badge);
    return card;
  }
  function button(label, action) {
    const b=node('button',label,'button button-ghost button-small'); b.type='button';
    b.addEventListener('click',action); return b;
  }
  function renderLists() {
    const incoming = $('intakes'), checked = $('sessions');
    incoming.replaceChildren(); checked.replaceChildren();
    if (!intakes.length) incoming.append(node('p','Нет заявок.','field-note'));
    for (const row of intakes) {
      const card = rowCard(row);
      if (row.id) {
        const b = button('Открыть заявку',()=>selectIntake(row.id));
        b.setAttribute('aria-pressed',String(row.id === selected)); card.append(b);
      }
      incoming.append(card);
    }
    if (!sessions.length) checked.append(node('p','Нет подтверждённых сессий.','field-note'));
    for (const row of sessions) {
      const card = rowCard(row);
      if (recheckAllowed(row)) card.append(button(staleCheck(row) ? 'Уточнить состояние проверки' : 'Перепроверить сессию',()=>recheck(row.sessionId)));
      else if (coolingDown(row)) card.append(node('small','Следующая проверка после ' + formatDate(cooldown(row))));
      checked.append(card);
    }
    renderLogin();
  }
  function renderLogin() {
    const row = currentIntake();
    $('login').hidden = !row;
    $('start').hidden = true;
    $('code-form').hidden = true;
    $('password-form').hidden = true;
    if (!row) {
      $('login-title').textContent = ''; $('login-state').textContent = '';
      code.value = ''; password.value = ''; return;
    }
    $('login-title').textContent = row.phone + ' · ' + statusLabel(row.status);
    let description = [row.application,roles[row.role]].filter(Boolean).join(' · ');
    if (!live) description += ' · Вход выключен.';
    if (!row.applicationCurrent) description += ' · Конфигурация приложения изменилась. Требуется проверка оператором.';
    if (coolingDown(row)) description += ' · Повторная операция после ' + formatDate(cooldown(row)) + '.';
    if (activeAttempts.has(row.status))
      description += expiry(row)==null ? ' · Срок попытки не подтверждён. Уточните его.'
        : expired(row) ? ' · Срок попытки истёк. Обновите состояние.' : ' · Попытка до ' + formatDate(expiry(row)) + '.';
    if (row.status === 'PENDING') description += ' · Доставку кода определяет Telegram.';
    if (row.status === 'AUTHORIZED') description += ' · Подтверждённый вход сам по себе не разрешает публикации.';
    if (['IDENTITY_CONFLICT','BLOCKED','RECONCILIATION_REQUIRED'].includes(row.status)) description += ' · Требуется ручная проверка. Новый вход недоступен.';
    if (row.errorMessage) description += ' · ' + row.errorMessage;
    $('login-state').textContent = description;
    if (live && row.applicationCurrent && (startable.has(row.status) || expiredAttempt(row))) {
      $('start').hidden = false;
      $('start').textContent = expiredAttempt(row) ? 'Проверить срок попытки' : 'Запросить код';
    }
    if (verifyAllowed(row,'CODE_REQUIRED')) $('code-form').hidden = false;
    if (verifyAllowed(row,'PASSWORD_REQUIRED')) $('password-form').hidden = false;
    if ($('code-form').hidden) code.value = '';
    if ($('password-form').hidden) password.value = '';
  }
  function selectIntake(id) {
    if (!authorized || pending || preview || !intakes.some(row=>row.id===id)) return;
    code.value = ''; password.value = ''; selected = id; alert('');
    renderLists(); updateControls();
    $('login-title').scrollIntoView?.({block:'nearest'});
  }
  function accessFailure(http) {
    return http === 401 || http === 403 || http === 503;
  }
  function genericError(http, payload) {
    if (http === 401 || http === 403) return 'Требуется действующий ключ оператора. Закройте окно, проверьте ключ и откройте раздел снова.';
    if (http === 503) return 'Пул аккаунтов отключён или временно недоступен.';
    let label = mappedMessage(payload?.code);
    if (http === 409 && !label) return 'Состояние изменилось. Проверьте актуальную версию перед новой операцией.';
    if (http === 429) {
      label ||= 'Повторная операция временно недоступна.';
      if (Number.isSafeInteger(payload?.retry_after) && payload.retry_after > 0 && payload.retry_after <= 86400)
        label += ' Повторите не ранее чем через ' + payload.retry_after + ' с.';
    }
    return label || 'Не удалось подтвердить операцию. Проверьте текущее состояние перед повтором.';
  }
  async function request(kind, path, body) {
    if (!opened || pending) return null;
    const token = ++generation;
    const current = () => opened && token === generation;
    pending = kind; const operation = new AbortController(); controller = operation;
    const signal = operation.signal;
    const timeout = window.setTimeout(()=>operation.abort(),35000);
    updateControls();
    try {
      const options = {method:body === undefined ? 'GET' : 'POST',credentials:'same-origin',cache:'no-store',signal};
      if (body !== undefined) { options.headers={'Content-Type':'application/json'}; options.body=JSON.stringify(body); }
      // operator-auth.v1.js supplies the same-origin X-Partizan-Operator-Key header.
      const response = await fetch(base + path,options);
      if (!current()) return null;
      if (!response.ok) {
        if (accessFailure(response.status)) {
          clearProtected(); alert(genericError(response.status),true); return null;
        }
        // Never render a server exception or provider error; only known codes and bounded timing.
        let error = {};
        try { const body = await response.json(); error = body?.detail && typeof body.detail==='object' ? body.detail : {}; } catch (_) {}
        if (!current()) return null;
        return {ok:false, message:genericError(response.status,error), retryAfter:
          Number.isSafeInteger(error.retry_after) && error.retry_after>0 && error.retry_after<=86400 ? error.retry_after : null};
      }
      const data = await response.json();
      if (!current()) return null;
      return {ok:true,data};
    } catch (_) {
      if (!current()) return null;
      return {ok:false,message:genericError(0)};
    } finally {
      window.clearTimeout(timeout);
      if (current()) { pending = null; controller = null; updateControls(); }
    }
  }
  async function load(message = '', error = false, keepSelection = false) {
    if (!opened || pending) return;
    const prior = keepSelection ? selected : null;
    clearSecrets(); clearDraft();
    authorized = false; content.hidden = true;
    alert(message,error);
    const result = await request('loading','');
    if (!result) return;
    if (!result.ok) {
      clearProtected(); alert(result.message,true); updateControls(); return;
    }
    const data = result.data;
    if (!data || !Array.isArray(data.applications) || !Array.isArray(data.intakes) || !Array.isArray(data.accounts)) {
      clearProtected(); alert('Не удалось прочитать актуальный реестр.',true); updateControls(); return;
    }
    applications = data.applications.map(app=>({name:safeName(app?.name),roles:Array.isArray(app?.roles)?app.roles.filter(x=>Object.hasOwn(roles,x)):[]}))
      .filter(app=>app.name && app.roles.length);
    intakes = data.intakes.map(entity).filter(row=>row?.id);
    sessions = data.accounts.map(entity).filter(row=>row?.sessionId);
    live = data.live_login_enabled === true;
    selected = intakes.some(row=>row.id===prior) ? prior : null;
    // Keep only revision-bound keys for explicit retries of start requests.
    for (const key of [...startKeys.keys()]) {
      if (!intakes.some(row=>row.id + ':' + row.revision===key)) startKeys.delete(key);
    }
    authorized = true; renderApps(); renderLists(); updateControls(); scheduleBoundaries();
  }
  async function previewImport(event) {
    event.preventDefault();
    if (!authorized || pending || preview || !application.value || !role.value) return;
    const raw = text.value;
    ++fileReadToken; text.value = ''; file.value = '';
    if (!raw.trim() || raw.length > maxText) { alert('Вставьте непустой список размером до 64 КБ.',true); return; }
    const app = applications.find(x=>x.name===application.value);
    if (!app?.roles.includes(role.value)) { alert('Выберите допустимое приложение и роль.',true); return; }
    const payload = {text:raw,application:app.name,role:role.value};
    alert('');
    const result = await request('preview','/import/preview',payload);
    if (!result) return;
    if (!result.ok) { clearDraft(); alert(result.message,true); updateControls(); return; }
    const data=result.data;
    if (!data || typeof data.preview_hash!=='string' || !/^[a-f0-9]{64}$/.test(data.preview_hash) ||
        !Array.isArray(data.rows) || [data.new_count,data.duplicate_count,data.error_count].some(v=>safeCount(v)===null)) {
      clearDraft(); alert('Не удалось прочитать проверенный список.',true); updateControls(); return;
    }
    // The exact draft remains in this closure until the explicit confirm or cancellation.
    // The inputs, DOM and browser storage never retain the raw list during review.
    draft = data.error_count===0 && data.new_count>0 ? payload : null;
    preview = {hash:data.preview_hash,newCount:data.new_count,errorCount:data.error_count};
    $('import-form').hidden = true;
    $('preview-result').hidden = false;
    $('preview-summary').textContent = 'Новых: ' + data.new_count + ' · Дубликатов: ' + data.duplicate_count + ' · Ошибок: ' + data.error_count;
    const rows = $('preview-rows'); rows.replaceChildren();
    for (const rawRow of data.rows) {
      const row = entity(rawRow);
      if (!row) continue;
      const hint = row.status==='ERROR' ? (mappedMessage(rawRow.error_code) || 'Строка не будет импортирована.') : '';
      rows.append(rowCard(row,{number:safeCount(rawRow.row),error:hint}));
    }
    if (data.error_count>0) alert('Исправьте ошибки и повторно проверьте список. Импорт не создан.',true);
    renderLogin(); updateControls();
  }
  async function confirmImport() {
    if (!authorized || pending || !draft || !preview || preview.newCount <= 0 || preview.errorCount > 0) return;
    const body={...draft,preview_hash:preview.hash,idempotency_key:newKey()};
    clearSecrets();clearDraft(); alert('');
    const result=await request('import','/import',body);
    if (!result) return;
    if (!result.ok || safeCount(result.data?.imported_count) == null) {
      await load(result.ok ? 'Импорт не подтверждён. Проверьте список заявок.' : result.message + ' Проверьте список заявок; повторный импорт требует новой проверки.',true);
      return;
    }
    await load('Создано заявок: ' + result.data.imported_count + '. Вход не инициирован.');
  }
  async function action(path, body, expectedId, success, session = false) {
    clearSecrets(); alert('');
    const result = await request('action',path,body);
    if (!result) return;
    if (!result.ok) {
      if (result.retryAfter) retryUntil.set((session ? 's:' : 'i:') + expectedId,Date.now()+result.retryAfter*1000);
      await load(result.message,true,true); return;
    }
    const row = entity(result.data);
    if (!row || (session ? row.sessionId : row.id) !== expectedId) {
      await load('Ответ требует проверки по актуальному реестру.',true,true); return;
    }
    if (session) sessions = sessions.map(item=>item.sessionId===expectedId ? row : item);
    else intakes = intakes.map(item=>item.id===expectedId ? row : item);
    if (!session && row.status==='AUTHORIZED') {
      await load('Вход подтверждён. Состояние сессии прочитано из реестра.',false,true); return;
    }
    alert(row.errorMessage || success,Boolean(row.errorMessage)); renderLists(); updateControls(); scheduleBoundaries();
  }
  function start() {
    const row=currentIntake();
    if (!authorized || pending || !startAllowed(row)) return;
    const key=row.id+':'+row.revision;
    if (!startKeys.has(key)) startKeys.set(key,newKey());
    action('/intakes/'+encodeURIComponent(row.id)+'/start',{expected_revision:row.revision,idempotency_key:startKeys.get(key)},row.id,
      'Состояние запроса обновлено.');
  }
  function verify(event, wanted, secret, key, suffix) {
    event.preventDefault();
    const row=currentIntake(), value=secret.value;
    secret.value = '';
    if (!authorized || pending || !verifyAllowed(row,wanted) || !value) return;
    if (key==='code' && !/^\d{3,10}$/.test(value)) { alert('Введите полученный цифровой код.',true); return; }
    action('/intakes/'+encodeURIComponent(row.id)+suffix,{expected_revision:row.revision,attempt_id:row.attemptId,[key]:value},row.id,
      'Состояние подтверждения обновлено.');
  }
  function recheck(id) {
    const row=sessions.find(item=>item.sessionId===id);
    if (!authorized || pending || !recheckAllowed(row)) return;
    action('/sessions/'+encodeURIComponent(id)+'/recheck',{expected_revision:row.revision},id,
      'Проверка сессии завершена.',true);
  }
  function shut() {
    if (!opened) return;
    opened = false; cancelRequests(); clearProtected(); alert('');
    if (dialog.open) dialog.close();
    state.textContent = 'Не загружено';
    trigger.focus();
  }
  trigger.addEventListener('click',()=>{
    if (opened || trigger.hidden) return;
    opened = true; clearProtected(); alert('');
    dialog.showModal();
    load();
  });
  close.addEventListener('click',shut);
  dialog.addEventListener('cancel',event=>{event.preventDefault();shut();});
  dialog.addEventListener('close',shut);
  // A changed operator credential invalidates already displayed sensitive state.
  document.addEventListener('input',event=>{
    if (opened && ['global-operator-key','operator-key'].includes(event.target?.id)) shut();
  });
  $('refresh').addEventListener('click',()=>load());
  application.addEventListener('change',()=>{updateRole();updateControls();});
  role.addEventListener('change',updateControls);
  $('import-form').addEventListener('submit',previewImport);
  $('discard').addEventListener('click',()=>{clearDraft();alert('');renderLists();updateControls();});
  $('confirm').addEventListener('click',confirmImport);
  $('login-back').addEventListener('click',()=>{selected=null;code.value='';password.value='';alert('');renderLists();updateControls();});
  $('start').addEventListener('click',start);
  $('code-form').addEventListener('submit',event=>verify(event,'CODE_REQUIRED',code,'code','/verify-code'));
  $('password-form').addEventListener('submit',event=>verify(event,'PASSWORD_REQUIRED',password,'password','/verify-password'));
  text.addEventListener('input',()=>{++fileReadToken;});
  file.addEventListener('change',async ()=>{
    const uploaded=file.files?.[0], token=generation, readToken=++fileReadToken;
    file.value = ''; text.value = '';
    if (!uploaded || !authorized || pending || preview) return;
    if (uploaded.size > maxText) { alert('Выберите CSV или TXT размером до 64 КБ.',true); return; }
    try {
      const contents=await (uploaded.text ? uploaded.text() : new Promise((resolve,reject)=>{
        const reader=new FileReader(); reader.onload=()=>resolve(reader.result); reader.onerror=reject; reader.readAsText(uploaded);
      }));
      if (opened && authorized && !pending && token===generation && readToken===fileReadToken) text.value=String(contents);
    } catch (_) { if (opened && token===generation && readToken===fileReadToken) alert('Не удалось прочитать файл.',true); }
  });
  window.addEventListener('pagehide',shut);
  clearProtected();
})();
