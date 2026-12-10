/* One spending-limit editor serves the wallet and the first paid action. */
(() => {
  const workspace = document.getElementById('workspace');
  if (!workspace) return;
  const dialog = document.createElement('dialog');
  dialog.id = 'workspace-spending-limit';
  dialog.className = 'workspace-evidence-dialog';
  dialog.setAttribute('aria-labelledby', 'spending-limit-title');
  document.body.append(dialog);

  const project = () => new URLSearchParams(location.search).get('project');
  const t = (en, ru) => window.PartizanLocale?.t(en, ru) ?? en;
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c =>
    ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[c]));
  const money = n => new Intl.NumberFormat(t('en-US', 'ru-RU'), {
    style:'currency', currency:'USD', maximumFractionDigits:6,
  }).format(n);
  const supported = b => b && Object.hasOwn(b, 'launch_limit_usd')
    && (b.launch_limit_usd === null || Number.isFinite(b.launch_limit_usd))
    && [b.used_usd, b.reserved_usd, b.available_usd].every(Number.isFinite);
  const floor = b => Math.max(.01, Math.ceil((b.used_usd + b.reserved_usd) * 100 - 1e-8) / 100);
  const amount = input => {
    const value = input.trim();
    if (!/^\d+(?:[.,]\d{1,2})?$/.test(value)) return null;
    const n = Number(value.replace(',', '.'));
    return n >= .01 && n <= 100000 ? n : null;
  };
  const nativeBudget = document.querySelector('.balance-card');
  const nativeLimit = document.createElement('section');
  nativeLimit.className = 'launch-limit-wallet';
  nativeLimit.hidden = true;
  nativeBudget?.append(nativeLimit);

  let snapshot, edit;
  const active = request => request === edit && request.projectId === project() && dialog.open;
  const summary = (label, value) => `<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`;
  const capLabel = n => n === null ? t('Not set', 'Не установлен') : money(n);
  function renderNativeBudget() {
    const b = snapshot?.balance;
    nativeLimit.hidden = !supported(b);
    if (nativeLimit.hidden) {nativeLimit.replaceChildren(); return;}
    nativeLimit.innerHTML = `<h3>${t('Spending limit for this launch','Лимит расходов на запуск')}</h3>
      <dl class="v3-facts">${summary(t('Current limit','Текущий лимит'), capLabel(b.launch_limit_usd))}
      ${Number.isFinite(b.launch_limit_remaining_usd) ? summary(t('Remaining under the limit','Остаток лимита'), money(b.launch_limit_remaining_usd)) : ''}</dl>
      <button type="button" class="text-button">${b.launch_limit_usd === null ? t('Set limit','Установить лимит') : t('Change limit','Изменить лимит')}</button>`;
  }
  nativeLimit.addEventListener('click', event => {
    if (event.target.closest('button')) window.dispatchEvent(new CustomEvent('partizan:open-spending-limit', {detail:{projectId:project()}}));
  });
  function close() {
    const opener = edit?.opener;
    edit = null;
    if (dialog.open) dialog.close();
    const target = opener?.isConnected ? opener : document.querySelector('#workspace-evidence-dialog[open] [data-v3-edit-limit]');
    target?.focus({preventScroll:true});
  }
  function render() {
    if (!edit) return;
    const b = edit.balance;
    const review = edit.step === 'review', saved = edit.step === 'saved', busy = edit.busy;
    const title = saved ? t('Spending limit saved', 'Лимит расходов сохранён')
      : review ? t('Confirm the new limit', 'Подтвердите новый лимит')
      : t('Spending limit for this launch', 'Лимит расходов на запуск');
    const facts = summary(t('Current limit','Текущий лимит'), capLabel(b.launch_limit_usd))
      + (review ? summary(t('New limit','Новый лимит'), money(edit.proposed)) : '')
      + summary(t('Already spent and reserved','Потрачено и зарезервировано'), money(b.used_usd + b.reserved_usd))
      + summary(t('Available wallet balance','Свободные средства на балансе'), money(b.available_usd));
    const header = `<header><h2 id="spending-limit-title" tabindex="-1">${title}</h2><button type="button" data-limit-close${busy ? ' disabled' : ''} aria-label="${t('Close','Закрыть')}">×</button></header>`;
    if (saved) {
      dialog.innerHTML = header + `<div class="workspace-evidence-body"><dl class="v3-facts">${facts}
        ${summary(t('Remaining under the limit','Остаток лимита'), money(b.launch_limit_remaining_usd))}</dl>
        <button class="button button-primary" type="button" data-limit-close>${t('Done','Готово')}</button></div>`;
      return;
    }
    const field = review
      ? `<label class="launch-limit-consent"><input name="confirm" type="checkbox" required${edit.confirmed ? ' checked' : ''}>
        <span>${t('I confirm this spending limit for the project.', 'Подтверждаю этот лимит расходов для проекта.')}</span></label>`
      : `<label class="launch-limit-amount">${t('New spending limit, USD', 'Новый лимит расходов, USD')}
        <input name="amount" inputmode="decimal" autocomplete="off" maxlength="12" value="${esc(edit.input)}" required></label>
        <p>${t('Minimum including spending and existing reservations', 'Минимум с учётом расходов и действующего резерва')} · ${money(floor(b))}</p>`;
    dialog.innerHTML = header + `<div class="workspace-evidence-body"><dl class="v3-facts">${facts}</dl>
      <p>${t('The limit includes project spending and fees. Funding and permission for paid tests are managed separately.',
        'Лимит включает расходы проекта и комиссии. Пополнение баланса и разрешение на рекламные тесты настраиваются отдельно.')}</p>
      <form><fieldset${busy || edit.blocked ? ' disabled' : ''}>${field}</fieldset>
      <p class="launch-limit-error" role="status">${esc(edit.message ? edit.message() : '')}</p>
      <div class="v3-actions">${review ? `<button type="button" class="text-button" data-limit-back${busy ? ' disabled' : ''}>${t('Back','Назад')}</button>` : ''}
      ${edit.blocked ? `<button type="button" class="button button-primary" data-limit-reload${busy ? ' disabled' : ''}>${t('Read current settings','Загрузить текущие настройки')}</button>`
        : `<button type="submit" class="button button-primary"${busy || (review && !edit.confirmed) ? ' disabled' : ''}>${busy ? t('Saving…','Сохраняем…')
          : review ? t('Save spending limit','Сохранить лимит') : t('Review limit','Проверить лимит')}</button>`}</div></form></div>`;
  }

  window.addEventListener('partizan:open-spending-limit', event => {
    if (event.detail?.projectId !== project() || snapshot?.id !== project() || !supported(snapshot.balance) || dialog.open) return;
    edit = {projectId:project(), balance:snapshot.balance, input:String(snapshot.balance.launch_limit_usd ?? ''),
      opener:document.activeElement, step:'amount', confirmed:false};
    render(); dialog.showModal();
    dialog.querySelector('[name=amount]').focus();
  });
  const remember = event => {
    const {projectId, data} = event.detail || {};
    if (projectId !== project() || data?.project?.project_id !== projectId) return;
    snapshot = {id:projectId, balance:data.autopilot?.growth_balance};
    renderNativeBudget();
  };
  window.addEventListener('partizan:workspace-snapshot', remember);
  window.addEventListener('partizan:workspace-ready', remember);
  window.addEventListener('partizan:languagechange', () => { renderNativeBudget(); if (edit) render(); });
  const clear = () => {snapshot = null; renderNativeBudget(); close();};
  document.getElementById('project-switcher')?.addEventListener('change', clear, true);
  window.addEventListener('partizan:workspace-loading', event => { if (snapshot?.id !== event.detail?.projectId) clear(); });
  window.addEventListener('partizan:workspace-refresh-failed', event => { if (event.detail?.accessLost) clear(); });
  new MutationObserver(() => { if (workspace.classList.contains('hidden')) clear(); })
    .observe(workspace, {attributes:true, attributeFilter:['class']});
  dialog.addEventListener('cancel', event => { event.preventDefault(); if (!edit?.busy) close(); });
  dialog.addEventListener('input', event => {
    if (!edit) return;
    if (event.target.name === 'amount') edit.input = event.target.value;
    if (event.target.name === 'confirm') {
      edit.confirmed = event.target.checked;
      dialog.querySelector('[type=submit]').disabled = !edit.confirmed;
    }
  });
  async function reload(request) {
    request.busy = true; render();
    try {
      const response = await fetch('/customer/workspace/' + encodeURIComponent(request.projectId), {credentials:'same-origin', cache:'no-store', signal:window.AbortSignal.timeout(15000)});
      const data = response.ok && await response.json();
      const b = data?.autopilot?.growth_balance;
      if (!active(request)) return;
      if (data?.project?.project_id !== request.projectId || !supported(b)) throw new Error();
      snapshot = {id:request.projectId, balance:b}; renderNativeBudget();
      window.dispatchEvent(new CustomEvent('partizan:spending-limit-read', {detail:{projectId:request.projectId, balance:b}}));
      Object.assign(request, {balance:b, step:'amount', confirmed:false, blocked:false, message:''});
    } catch {
      if (active(request)) request.message = () => t('Could not read the spending limit. Try again.', 'Не удалось загрузить лимит. Попробуйте ещё раз.');
    } finally { if (active(request)) {request.busy = false; render();} }
  }
  dialog.addEventListener('click', event => {
    if (!edit) return;
    if (!edit.busy && event.target.closest('[data-limit-close]')) close();
    else if (!edit.busy && event.target.closest('[data-limit-back]')) {
      Object.assign(edit, {step:'amount', confirmed:false, message:''}); render();
    } else if (!edit.busy && event.target.closest('[data-limit-reload]')) reload(edit);
  });
  dialog.addEventListener('submit', async event => {
    event.preventDefault();
    const request = edit;
    if (!request || !active(request) || request.busy || request.blocked) return;
    if (request.step === 'amount') {
      request.input = event.target.elements.amount.value;
      const n = amount(request.input);
      if (n === null || n < floor(request.balance)) {
        request.message = () => t(`Enter an amount between ${money(floor(request.balance))} and ${money(100000)}, with up to two decimal places.`,
          `Введите сумму от ${money(floor(request.balance))} до ${money(100000)} с точностью до цента.`);
        render(); dialog.querySelector('[name=amount]').focus(); return;
      }
      Object.assign(request, {step:'review', proposed:n, confirmed:false, message:''}); render();
      dialog.querySelector('[name=confirm]').focus(); return;
    }
    if (request.step !== 'review' || !request.confirmed || !event.target.elements.confirm.checked) return;
    request.busy = true; render();
    try {
      const response = await fetch('/customer/workspace/' + encodeURIComponent(request.projectId) + '/spending-limit', {
        method:'PUT', credentials:'same-origin', signal:window.AbortSignal.timeout(15000), headers:{'Content-Type':'application/json'},
        body:JSON.stringify({limit_usd:request.proposed, previous_limit_usd:request.balance.launch_limit_usd, confirm_limit:true}),
      });
      const result = await response.json();
      if (!active(request)) return;
      if (!response.ok || !supported(result) || result.launch_limit_usd !== request.proposed || !Number.isFinite(result.launch_limit_remaining_usd)) {
        request.message = typeof result?.detail === 'string'
          ? () => window.PartizanLocale?.copy?.(result.detail) ?? result.detail
          : () => t('The new limit could not be confirmed. Read current settings before continuing.',
            'Не удалось подтвердить новый лимит. Загрузите текущие настройки перед продолжением.');
        request.blocked = true;
        return;
      }
      snapshot = {id:request.projectId, balance:result}; renderNativeBudget();
      Object.assign(request, {balance:result, step:'saved'});
      window.dispatchEvent(new CustomEvent('partizan:spending-limit-saved', {detail:{projectId:request.projectId, balance:result}}));
    } catch {
      if (active(request)) {
        request.blocked = true;
        request.message = () => t('Could not confirm the change. Read current settings to check the saved limit.',
          'Подтвердить изменение не удалось. Загрузите текущие настройки, чтобы проверить сохранённый лимит.');
      }
    } finally {
      if (active(request)) {request.busy = false; render(); dialog.querySelector('#spending-limit-title').focus();}
    }
  });
})();
