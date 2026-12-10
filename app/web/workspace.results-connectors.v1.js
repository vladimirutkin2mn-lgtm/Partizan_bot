/* Owner-controlled alternatives to instrumenting the product's server. */
(() => {
  const renders = new WeakMap();
  const providers = {ga4: 'Google Analytics 4', metrica: 'Yandex Metrica'};
  const sources = {telegram: 'Telegram', meta: 'Meta', other: 'Other'};
  const el = (tag, text) => {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    return node;
  };
  const actions = (...controls) => {
    const row = el('div');
    row.className = 'rc-actions';
    row.append(...controls);
    return row;
  };
  const button = (text, action) => {
    const node = el('button', text);
    node.type = 'button';
    node.className = 'button button-secondary';
    node.dataset.rcAction = action;
    return node;
  };
  const field = (label, control) => {
    const node = el('label', label);
    node.className = 'rc-field';
    node.append(control);
    return node;
  };
  const input = (value, name) => {
    const node = el('input');
    node.value = value || '';
    node.name = name;
    return node;
  };
  const sourcePicker = () => {
    const select = el('select');
    for (const [value, label] of Object.entries(sources)) {
      const option = el('option', label);
      option.value = value;
      select.append(option);
    }
    return select;
  };
  const secureUrl = (value, hosts) => {
    try {
      const url = new URL(value);
      if (url.protocol === 'https:' && !url.username && !url.password && !url.port && hosts.includes(url.hostname)) return url;
    } catch { /* Invalid external URL. */ }
    return null;
  };
  const utc = value => {
    const stamp = new Date(value);
    return value && Number.isFinite(stamp.getTime()) ? stamp.toISOString().slice(0, 16).replace('T', ' ') + ' UTC' : '';
  };
  function mount(node, {asset, request, updateStatus, isCurrent, productId, productUrl}) {
    const token = {};
    renders.set(node, token);
    const current = () => renders.get(node) === token && isCurrent() && node.isConnected;
    const content = el('div'), notice = el('p');
    notice.setAttribute('role', 'status');
    if (!['website', 'group', 'channel'].includes(asset)) { node.replaceChildren(); return; }
    const website = asset === 'website';
    const base = website ? '/analytics' : '/telegram-membership';
    const title = el('h3', website ? 'Use existing website analytics' : 'Track joins with Telegram');
    node.replaceChildren(title, content, notice);
    let busy = false, connectUrl = null;
    const run = async action => {
      if (busy || !current()) return;
      busy = true;
      notice.textContent = content.childElementCount ? '' : 'Reading connection…';
      for (const control of content.querySelectorAll('button, input, select')) control.disabled = true;
      node.setAttribute('aria-busy', 'true');
      try {
        await action();
        if (current() && (window.PartizanLocale?.originalText(notice) ?? notice.textContent) === 'Reading connection…') notice.textContent = '';
      } catch (error) {
        if (current()) {
          if (!content.childElementCount) content.append(button('Try again', 'reload'));
          notice.textContent = error?.message || 'The connection could not be updated. Please try again.';
        }
      } finally {
        if (current()) {
          for (const control of content.querySelectorAll('button, input, select')) control.disabled = false;
          node.setAttribute('aria-busy', 'false');
        }
        busy = false;
      }
    };
    const copyField = (label, value) => {
      const box = el('div'), text = input(value, 'rc-link');
      box.className = 'rc-copy rc-fields';
      text.readOnly = true;
      const copy = button('Copy link', 'copy');
      copy.addEventListener('click', async () => {
        if (!current()) return;
        try {
          await navigator.clipboard.writeText(text.value);
          if (current()) notice.textContent = 'Link copied.';
        } catch {
          if (current()) { text.focus(); text.select(); notice.textContent = 'The link is selected. Copy it to use it in a placement.'; }
        }
      });
      box.append(field(label, text), copy);
      return box;
    };
    const taggedLink = () => {
      if (!productId || !productUrl) return;
      let url;
      try { url = new URL(productUrl); } catch { return; }
      if (!['https:', 'http:'].includes(url.protocol) || url.username || url.password) return;
      url.searchParams.set('utm_source', 'partizan');
      url.searchParams.set('utm_campaign', productId);
      const source = sourcePicker();
      url.searchParams.set('utm_medium', source.value);
      const copy = copyField('Link for this placement', url.href);
      source.addEventListener('change', () => {
        url.searchParams.set('utm_medium', source.value);
        copy.querySelector('input').value = url.href;
      });
      content.append(field('Placement channel', source), copy);
    };
    const renderAnalytics = data => {
      if (!current()) return;
      content.replaceChildren();
      const names = (data.available_providers || []).filter(key => Object.hasOwn(providers, key));
      if (!data.authorized || !Object.hasOwn(providers, data.provider)) {
        if (!names.length) {
          content.append(el('p', 'Website analytics providers are unavailable here. You can connect server events for this goal.'));
          return;
        }
        content.append(el('p', 'Use a goal you already track on your website. Sign in with an account that can read its reports.'));
        const row = actions();
        for (const provider of names) {
          const connect = button('Connect ' + providers[provider], 'authorize');
          connect.dataset.provider = provider;
          row.append(connect);
        }
        content.append(row);
        return;
      }
      const ga = data.provider === 'ga4';
      const sourceName = providers[data.provider];
      const id = input(data.property_id, 'property_id'), goal = input(data.goal, 'goal');
      id.inputMode = 'numeric'; id.required = goal.required = true;
      id.pattern = '[0-9]+';
      if (ga) goal.placeholder = 'sign_up';
      else { goal.inputMode = 'numeric'; goal.pattern = '[0-9]+'; }
      const form = el('form');
      form.className = 'rc-fields';
      const save = button('Read goal results', 'report');
      save.type = 'submit';
      form.append(field(ga ? 'GA4 property ID' : 'Metrica counter ID', id),
        field(ga ? 'GA4 event name' : 'Metrica goal ID', goal), save);
      form.addEventListener('submit', event => {
        event.preventDefault();
        if (!form.reportValidity()) return;
        run(async () => renderAnalytics(await request(base, 'PUT', {
          property_id: id.value.trim(), goal: goal.value.trim(),
        })));
      });
      content.append(el('p', sourceName + ' is authorized.'), form);
      const report = data.report;
      if (report) {
        content.append(el('h4', 'Goal completions by channel'),
          el('p', report.start_date + ' to ' + report.end_date + ' · ' + report.total + ' total'));
        const list = el('ul');
        for (const row of report.by_source || []) {
          const label = row.source === 'unknown' ? 'Channel unavailable' : sources[row.source] || row.source;
          list.append(el('li', label + ' · ' + row.count));
        }
        if (list.childElementCount) content.append(list);
        const received = utc(report.received_at);
        if (received) content.append(el('p', 'Report received ' + received));
        updateStatus?.(sourceName + ' report received' + (received ? ' · ' + received : ''));
        content.append(button('Refresh report', 'refresh-report'));
      }
      content.append(el('p', 'This report includes campaign traffic tagged for this project. Place a tagged link in each channel.'));
      taggedLink();
      content.append(button('Disconnect ' + sourceName, 'disconnect'));
    };
    const renderMembership = data => {
      if (!current()) return;
      content.replaceChildren();
      if (!data.available) {
        content.append(el('p', 'In Telegram, open your ' + asset + ' settings and create a named invite link for each placement. Telegram shows joins for each link in Invite Links. Those counts stay in Telegram.'));
        return;
      }
      const connected = data.chat_title && (asset === 'channel' ? data.chat_type === 'channel' : ['group', 'supergroup'].includes(data.chat_type));
      if (!connected) {
        content.append(el('p', 'Add @' + data.bot_username + ' as an administrator of your ' + asset + ' with permission to invite users. Then choose the ' + asset + ' in a private chat with the bot.'));
        if (!connectUrl) content.append(button('Choose ' + asset + ' in Telegram', 'challenge'));
        else {
          const link = el('a', 'Open Telegram');
          link.href = connectUrl.href; link.target = '_blank'; link.rel = 'noopener noreferrer';
          content.append(actions(link, button('Check connection', 'reload'), button('Get a new connection link', 'challenge')));
        }
        return;
      }
      connectUrl = null;
      const latest = utc(data.last_join_at);
      content.append(el('p', 'Connected to ' + data.chat_title + '. Use a separate invite link in each placement channel.'));
      if (latest) content.append(el('p', 'Last confirmed join · ' + latest));
      updateStatus?.(latest ? 'Latest confirmed join · ' + latest : 'Telegram connected · awaiting a confirmed join');
      const picker = sourcePicker();
      picker.name = 'rc-membership-source';
      const links = Array.isArray(data.links) ? data.links : [];
      for (const row of links) {
        const url = secureUrl(row.invite_url, ['t.me']);
        if (!url) continue;
        content.append(copyField((sources[row.source] || row.source) + ' · ' + row.joins + ' confirmed joins', url.href));
      }
      for (const option of [...picker.options]) {
        if (links.some(link => link.source === option.value)) option.remove();
      }
      if (picker.options.length) {
        content.append(actions(field('Placement channel', picker), button('Create invite link', 'create-invite')));
      }
      content.append(button('Refresh joins', 'reload'));
    };
    let membership;
    const read = async () => {
      const data = await request(base);
      if (!current()) return;
      if (website) {
        renderAnalytics(data);
        const here = new URL(location.href);
        const result = here.searchParams.get('results_analytics');
        if (result === 'failed' || result === 'declined') {
          notice.textContent = result === 'declined' ? 'Analytics authorization was cancelled.' : 'Analytics authorization failed. Try connecting again.';
          here.searchParams.delete('results_analytics');
          history.replaceState(history.state, '', here.href);
        }
      } else {
        membership = data;
        renderMembership(data);
      }
    };
    content.addEventListener('click', event => {
      const control = event.target.closest('button');
      if (!control || !content.contains(control) || !current()) return;
      const action = control.dataset.rcAction;
      if (action === 'reload') return void run(read);
      if (action === 'authorize') return void run(async () => {
        const provider = control.dataset.provider;
        const data = await request(base + '/authorize', 'POST', {provider});
        if (!current()) return;
        const url = secureUrl(data.authorization_url, provider === 'ga4' ? ['accounts.google.com'] : ['oauth.yandex.com']);
        if (!url) throw new Error('The provider authorization URL could not be verified.');
        location.assign(url.href);
      });
      if (action === 'refresh-report') return void run(async () => renderAnalytics(await request(base + '/refresh', 'POST')));
      if (action === 'disconnect') {
        control.replaceWith(el('p', 'Disconnect analytics reporting for this project?'),
          actions(button('Disconnect analytics', 'confirm-disconnect'), button('Keep connection', 'reload')));
        return;
      }
      if (action === 'confirm-disconnect') return void run(async () => {
        await request(base, 'DELETE');
        if (current()) { updateStatus?.(''); await read(); }
      });
      if (action === 'challenge') return void run(async () => {
        const data = await request(base + '/challenge', 'POST', {asset_type: asset});
        if (!current()) return;
        connectUrl = secureUrl(data.connect_url, ['t.me']);
        if (!connectUrl) throw new Error('The Telegram connection link could not be verified.');
        renderMembership(membership);
      });
      if (action === 'create-invite') return void run(async () => {
        const source = content.querySelector('[name="rc-membership-source"]').value;
        const data = await request(base + '/links', 'POST', {source});
        if (current()) { membership = data; renderMembership(data); }
      });
    });
    return run(read);
  }
  window.PartizanResultConnectors = {mount};
})();
