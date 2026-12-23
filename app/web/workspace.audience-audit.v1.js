/* Saved operator evidence. Opening this disclosure never starts research. */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const workspace = $('workspace');
  const activity = workspace?.querySelector('[data-tab-panel="activity"]');
  if (!activity) return;
  const currentProject = () => $('project-switcher')?.value || new URLSearchParams(location.search).get('project');
  const ru = () => document.documentElement.lang === 'ru';
  const t = (en, russian) => ru() ? russian : en;
  const locale = () => ru() ? 'ru-RU' : 'en-GB';
  const missing = () => t('Not recorded', 'Нет данных');
  const el = (tag, value, css) => {
    const node = document.createElement(tag);
    if (css) node.className = css;
    if (value != null) node.textContent = value;
    return node;
  };
  const note = text => el('p', text, 'audit-note');
  function disclosure(parent, title) {
    const row = el('details');
    row.append(el('summary', title));
    parent.append(row);
    return row;
  }
  function facts(parent, pairs) {
    const list = el('dl');
    for (const [label, value] of pairs) {
      const item = el('div');
      item.append(el('dt', label), el('dd', Array.isArray(value) ? value.join(' · ') || '—' : value ?? missing()));
      list.append(item);
    }
    parent.append(list);
  }
  const duration = ms => Number.isFinite(ms)
    ? (ms / 1000).toLocaleString(locale(), {maximumFractionDigits:3}) + t(' s',' с') : missing();
  const dollars = value => {
    if (value == null || value === '' || !Number.isFinite(Number(value))) return missing();
    const format = new Intl.NumberFormat(locale(), {style:'currency', currency:'USD', maximumFractionDigits:6});
    return value > 0 && value < .000001 ? '<' + format.format(.000001) : format.format(value);
  };
  function readings(parent, calls = []) {
    if (!calls?.length) {
      parent.append(note(t('No model, token or cost records for this step.', 'Для этапа нет записей о модели, токенах и расходах.')));
      return;
    }
    for (const call of calls) {
      const label = [call.model || missing(), duration(call.duration_ms),
        t('Estimated cost','Оценка затрат') + ' · ' + dollars(call.estimated_cost_usd)].join('   /   ');
      facts(disclosure(parent, label), [
        [t('Input tokens','Входные токены'), call.input_tokens],
        [t('Cached input','Из них из кеша'), call.cached_input_tokens],
        [t('Output tokens','Выходные токены'), call.output_tokens],
        [t('Reasoning tokens','Из них на рассуждение'), call.reasoning_tokens],
        [t('Reasoning effort','Уровень рассуждений'), call.reasoning_effort],
        [t('Web search calls','Вызовы веб-поиска'), call.web_search_calls],
        [t('Pricing version','Версия тарифа'), call.pricing_version],
      ]);
    }
  }
  function searchAttempts(parent, attempts) {
    if (!attempts?.length) return;
    const surfaces = {chat:t('Chat','Чат'), channel:t('Channel','Канал'), community:t('Community','Сообщество')};
    const outcomes = {
      error:t('Request failed','Ошибка запроса'),
      empty:t('No sources returned','Источник не вернул ссылок'),
      cached_rejections:t('Previously rejected links','Ранее отклонённые ссылки'),
      no_cached_hits:t('No saved matches','В кеше нет подходящих ссылок'),
    };
    const reasons = {
      accepted:t('Passed the web filters','Прошёл фильтры веб-поиска'),
      invite:t('Private link or invitation','Закрытая ссылка или приглашение'),
      unsupported_address:t('Not a public Telegram address','Неподходящий адрес Telegram'),
      parameters:t('Unsupported link parameters','Недопустимые параметры ссылки'),
      own_product:t('Product’s own address','Ссылка на свой продукт'),
      bot:t('Bot','Бот'), service:t('Service page','Служебная страница'),
      missing_evidence:t('No supporting text','Нет содержательного фрагмента'),
      boilerplate:t('Generic Telegram message','Служебный текст Telegram'),
      language_unknown:t('Language unclear or unsupported','Язык не определён или не поддерживается'),
      language_mismatch:t('Language outside selection','Язык вне выбранных'),
    };
    const fresh = attempts.filter(attempt => !attempt.cached);
    const hits = fresh.flatMap(attempt => attempt.results);
    parent.append(el('h4',t('Telegram queries','Запросы по Telegram')));
    facts(parent, [
      [t('New queries','Новые запросы'),fresh.length],
      [t('Cache reads','Проверки кеша'),attempts.length - fresh.length],
      [t('Links returned by new queries','Получено ссылок по новым запросам'),hits.length],
      [t('Passed filters on new queries','Прошли фильтры по новым запросам'),
        hits.filter(hit => hit.reason === 'accepted').length],
    ]);
    parent.append(note(t('Each query shows up to two cited links. The model can use web search several times per query.',
      'Для каждого запроса показаны до двух ссылок из ответа. За один ответ модель может обратиться к веб-поиску несколько раз.')));
    for (const [index, item] of attempts.entries()) {
      const result = outcomes[item.outcome] || t('Links checked', 'Проверено ссылок') + ' · ' + item.results.length;
      const title = [(index + 1) + '. ' + item.language.toUpperCase(), surfaces[item.surface],
        item.cached ? t('Cache','Кеш') : t('New','Новый'), result].join(' · ');
      const row = disclosure(parent, title);
      row.className = 'audit-query';
      row.append(el('p',item.query,'audit-phrase'));
      const fields = [[t('Segment rank','Номер сегмента'),item.rank],
        [t('Duration','Время'),duration(item.duration_ms)]];
      for (const [n, hit] of item.results.entries()) {
        const label = hit.target || t('Link','Ссылка') + ' ' + (n + 1);
        fields.push([label, [reasons[hit.reason],hit.language?.toUpperCase(),
          hit.tracking_removed && t('UTM tags removed','UTM-метки удалены')].filter(Boolean).join(' · ')]);
      }
      facts(row,fields);
    }
    parent.append(note(t('Check the discussion and posting permissions in Telegram before using a lead.',
      'Обсуждение и право писать нужно проверить отдельно в Telegram.')));
  }
  function segment(parent, item) {
    const row = disclosure(parent, item.rank + '. ' + item.title);
    const score = item.score == null ? '—' : item.score.toLocaleString(locale()) + ' / 100';
    row.firstChild.append(el('strong', score));
    const pairs = [
      [t('Description','Описание'), item.description], [t('Need','Потребность'), item.pain],
      [t('Desired outcome','Ожидаемый результат'), item.desired_outcome],
      [t('Trigger','Повод для поиска'), item.trigger],
      [t('Alternatives','Альтернативы'), item.alternatives],
      [t('Willingness to pay','Готовность платить'), item.willingness_to_pay],
      [t('Message hook','Что может заинтересовать'), item.message_hook],
      [t('Rationale','Обоснование'), item.rationale],
      [t('Score explanation','Пояснение оценки'), item.score_explanation],
    ];
    if (item.duplicate_of) pairs.unshift([t('Similar to','Повтор сегмента'), item.duplicate_of]);
    facts(row, pairs);
    const labels = {
      pain_intensity:t('Need intensity','Острота потребности'),
      purchase_intent:t('Purchase intent','Намерение купить'),
      willingness_to_pay:t('Willingness to pay','Готовность платить'),
      ease_of_targeting:t('Ease of targeting','Доступность аудитории'),
      market_size:t('Market size','Размер рынка'),
      competitive_headroom:t('Competitive headroom','Конкурентные возможности'),
      speed_of_validation:t('Speed of validation','Скорость проверки'),
    };
    const scores = Object.entries(item.score_breakdown || {});
    if (scores.length) facts(disclosure(row, t('Score breakdown · out of 10','Оценки по критериям · из 10')),
      scores.map(([key,value]) => [labels[key] || key, value]));
  }
  function report(parent, data) {
    const source = {
      MODEL:t('Model output','Ответ модели'),
      NO_PROVIDER:t('Templates · no provider configured','Шаблоны · модель не подключена'),
      PROVIDER_ERROR:t('Templates · generation failed','Шаблоны · ошибка генерации'),
      LEGACY_TEMPLATE:t('Template marker in the saved result','В сохранённых данных есть признак шаблона'),
    };
    const date = new Date(data.created_at);
    facts(parent, [
      [t('Source','Источник'), source[data.source] || t('Unknown','Неизвестен')],
      [t('Generated / ranked','Сформировано / в рейтинге'), (data.generated_count ?? '—') + ' / ' + (data.ranked_count ?? '—')],
      [t('Product revision','Версия продукта'), data.revision?.slice(0,12)],
      [t('Generated at','Дата генерации'), data.created_at && Number.isFinite(date.getTime())
        ? date.toLocaleString(locale(), {timeZone:'Europe/Moscow', dateStyle:'medium', timeStyle:'medium'}) + t(' MSK',' МСК') : null],
      [t('Generation time','Время генерации'), duration(data.duration_ms)],
    ]);
    readings(parent, data.calls);
    parent.append(note(t('Costs are internal estimates for recorded responses. Missing records do not imply zero cost.',
      'Указана оценка внутренних затрат по сохранённым ответам. Пропуски нельзя считать нулевым расходом.')));
    const web = data.preview;
    if (web) {
      const states = {
        FOUND:t('Result found','Есть результат'), NOT_RUN:t('Not run','Не запускался'),
        NEEDS_MORE_RESEARCH:t('More evidence needed','Недостаточно данных'),
        UNAVAILABLE:t('Unavailable','Недоступен'),
      };
      const webStep = disclosure(parent, [t('First web search','Первичный веб-поиск'),
        states[web.status] || missing(), duration(web.duration_ms)].join(' · '));
      if (web.title || web.query || web.rationale || !web.attempts?.length) {
        facts(webStep, [[t('Search query','Запрос'), web.query], [t('Result','Результат'), web.title],
          [t('Rationale','Обоснование'), web.rationale]]);
      }
      searchAttempts(webStep, web.attempts);
      if (web.telegram_invite) webStep.append(note(t(
        'This result is a Telegram invite. It does not establish audience fit or posting rights.',
        'Найдена ссылка-приглашение в Telegram. По ней нельзя подтвердить состав аудитории и право писать.'
      )));
      readings(webStep, web.calls);
    } else parent.append(note(t('No web search record for this version.',
      'Для этой версии нет данных о первичном веб-поиске.')));
    parent.append(el('h3', t('Ranked audience segments','Рейтинг сегментов аудитории')),
      note(t('Scores indicate testing priority. Customer demand is unverified.',
        'Баллы определяют приоритет проверки. Фактический спрос ещё предстоит измерить.')));
    for (const item of data.icps) segment(parent, item);
    if (data.duplicate_clusters?.length) {
      facts(disclosure(parent, t('Grouped duplicates','Группы повторов')),
        data.duplicate_clusters.map(group => [group.canonical, group.duplicates]));
    }
    if (data.messages?.length && ['RECORDED','RECONSTRUCTED'].includes(data.prompt_kind)) {
      const recorded = data.prompt_kind === 'RECORDED';
      const messages = disclosure(parent, recorded ? t('Recorded prompt','Сохранённый промпт')
        : t('Reconstructed prompt','Восстановленный промпт'));
      if (!recorded) messages.append(note(t('Rebuilt from current code and saved facts. The original request may have differed.',
        'Собран по текущему коду и сохранённым фактам. Исходный запрос мог отличаться.')));
      for (const message of data.messages) messages.append(el('h4',message.role), el('pre',message.content));
    } else parent.append(note(t('Prompt unavailable.', 'Промпт недоступен.')));
    if (data.candidates?.length) {
      const output = disclosure(parent, data.source === 'MODEL'
        ? t('Model output before ranking · JSON','Ответ модели до ранжирования · JSON')
        : t('Candidates before ranking · JSON','Кандидаты до ранжирования · JSON'));
      output.append(el('pre', JSON.stringify(data.candidates, null, 2)));
    } else parent.append(note(t('The original candidates were not saved. Only the ranked result is available.',
      'Исходные кандидаты не сохранились. Доступен результат ранжирования.')));
    parent.append(note(t('Sensitive details may be redacted.', 'Чувствительные данные могут быть скрыты.')));
  }

  const panel = el('details');
  panel.id = 'workspace-audience-audit';
  panel.dataset.designGroup = 'research';
  panel.dataset.i18nIgnore = '';
  const summary = el('summary'), body = el('div'), status = el('p');
  status.setAttribute('role','status');
  panel.append(summary, status, body);
  let projectId, request, payload, failed, observedRevision;
  function render() {
    summary.textContent = t('How audience segments were generated','Как сформированы сегменты аудитории');
    const opened = [...body.querySelectorAll('details')].map(node => node.open);
    body.replaceChildren();
    status.textContent = '';
    if (!panel.open) return;
    if (failed) {
      status.textContent = t('Could not read saved results.', 'Не удалось прочитать сохранённые результаты.');
      const retry = el('button', t('Retry','Повторить'), 'ws-text-link');
      retry.type = 'button';
      retry.addEventListener('click', load);
      body.append(retry);
    } else if (!payload) status.textContent = t('Reading saved results…', 'Читаем сохранённые результаты…');
    else if (payload.status === 'READY' && payload.icps?.length) {
      report(body, payload);
      body.querySelectorAll('details').forEach((node,index) => { if (opened[index]) node.open = true; });
    } else {
      const messages = {
        NOT_GENERATED:t('No saved audience segments yet.', 'Сохранённых сегментов пока нет.'),
        STALE:t('The saved segments belong to an earlier product version.', 'Сегменты относятся к прежней версии продукта.'),
      };
      status.textContent = messages[payload.status] || t('No data available for this version.', 'Данные этой версии недоступны.');
    }
  }
  function clear() {
    request?.abort();
    request = payload = null;
    failed = false;
    body.replaceChildren();
    status.textContent = '';
  }
  function remove() {
    clear();
    projectId = null;
    panel.open = false;
    panel.remove();
  }
  async function load() {
    if (request || !panel.open || !projectId || projectId !== currentProject()) return;
    const id = projectId, controller = new AbortController();
    request = controller;
    observedRevision = undefined;
    failed = false;
    render();
    const valid = () => request === controller && id === currentProject() && panel.open && !workspace.classList.contains('hidden');
    const timer = setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch('/customer/workspace/' + encodeURIComponent(id) + '/audience-audit', {
        method:'GET', credentials:'same-origin', cache:'no-store', signal:controller.signal,
      });
      if (!valid()) return;
      if ([401,403,404].includes(response.status)) { remove(); return; }
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (!valid()) return;
      if (data.project_id !== id) throw new Error();
      payload = data.status === 'READY' && observedRevision !== undefined && observedRevision !== data.revision
        ? {status:'STALE'} : data;
      render();
    } catch {
      if (valid()) { failed = true; render(); }
    } finally {
      clearTimeout(timer);
      if (request === controller) request = null;
    }
  }
  function receive({detail}) {
    const id = detail?.projectId;
    if (!id || id !== currentProject() || detail.data?.project?.project_id !== id) return;
    if (detail.data.audience_audit_available !== true || workspace.classList.contains('hidden')) return remove();
    if (id === projectId) return;
    remove();
    projectId = id;
    render();
    const anchor = $('workspace-strategy-summary') || $('workspace-growth-plan');
    panel.toggleAttribute('data-design-hidden', !anchor || anchor.hasAttribute('data-design-hidden'));
    if (anchor) anchor.after(panel);
    else activity.append(panel);
  }
  panel.addEventListener('toggle', () => panel.open ? load() : clear());
  window.addEventListener('partizan:languagechange', render);
  window.addEventListener('partizan:workspace-ready', receive);
  window.addEventListener('partizan:workspace-snapshot', receive);
  window.addEventListener('partizan:workspace-loading', remove);
  window.addEventListener('partizan:workspace-refresh-failed', ({detail}) => {
    if (detail?.projectId === projectId && detail.accessLost) remove();
  });
  window.addEventListener('partizan:product-evidence-ready', ({detail}) => {
    if (detail?.projectId !== projectId || !panel.open || detail.data?.product_revision_id === undefined) return;
    observedRevision = detail.data.product_revision_id;
    if (payload?.status === 'READY' && payload.revision !== observedRevision) {
      panel.open = false;
      clear();
    }
  });
  $('project-switcher')?.addEventListener('change', remove, true);
  new MutationObserver(() => {
    if (workspace.classList.contains('hidden')) remove();
  }).observe(workspace, {attributes:true, attributeFilter:['class']});
  window.dispatchEvent(new CustomEvent('partizan:workspace-snapshot-request'));
})();
