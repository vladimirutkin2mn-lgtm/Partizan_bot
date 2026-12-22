/* A separate photo-only story workflow. Opening the view only reads retained snapshots. */
(() => {
  'use strict';
  const messages = {
    STORY_WEEKLY_LIMIT:['The weekly story limit was reached.', 'Достигнут недельный лимит историй.'],
    STORY_MONTHLY_LIMIT:['The monthly story limit was reached.', 'Достигнут месячный лимит историй.'],
    STORY_ACTIVE_LIMIT:['Telegram limits active stories. Wait for one to expire.', 'Лимит активных историй в Telegram исчерпан. Дождитесь окончания одной из них.'],
    STORY_PREMIUM_REQUIRED:['Telegram requires Premium for this account.', 'Для этого аккаунта Telegram требует Premium.'],
    STORY_FLOOD_WAIT:['Telegram requested a pause.', 'Telegram попросил сделать паузу.'],
    STORY_LIMIT:['Telegram limits stories for this account.', 'Telegram ограничил публикацию историй для этого аккаунта.'],
    STORY_ACCOUNT_CHANGED:['The connected account changed. Refresh the profile.', 'Аккаунт изменился. Обновите профиль.'],
    STORY_AVATAR_CHANGED:['The avatar changed. Refresh the profile before creating a new draft.', 'Аватар изменился. Обновите профиль перед созданием нового черновика.'],
    STORY_UNAVAILABLE:['Telegram stories are unavailable right now.', 'Истории Telegram сейчас недоступны.'],
    STORY_UNCONFIRMED:['Delivery is uncertain. Check Telegram before taking any further action.', 'Статус публикации неизвестен. Проверьте историю в Telegram.'],
    STORY_IMAGE_UNAVAILABLE:['Image generation is unavailable.', 'Создание фотографий сейчас недоступно.'],
    STORY_IMAGES_DISABLED:['Story images are turned off in Partizan.', 'Создание фото для историй выключено в Партизане.'],
    STORY_REVIEW_DISABLED:['Photo checks are turned off in Partizan.', 'Проверка фото выключена в Партизане.'],
    STORY_PROVIDER_MISSING:['Partizan needs a connection to OpenAI for stories.', 'Для историй в Партизане нужно настроить подключение к OpenAI.'],
    STORY_MODEL_UNAVAILABLE:['Partizan needs a supported image model for stories.', 'Для историй в Партизане нужна совместимая модель создания фото.'],
    STORY_REVIEW_UNAVAILABLE:['Partizan needs a model that can check photos.', 'В Партизане нужно настроить модель для проверки фото.'],
    STORY_PROVIDER_DENIED:['OpenAI denied access to the model. Ask support to check access.', 'OpenAI не дал доступ к модели. Обратитесь в поддержку Партизана.'],
    STORY_PROVIDER_BUSY:['OpenAI reached a usage limit. Partizan will not retry automatically.', 'Достигнут лимит OpenAI. Партизан не будет повторять запрос автоматически.'],
    STORY_PHOTO_INVALID:['Choose a 9:16 JPEG, PNG or WebP up to 4 MiB, at least 720 px wide and at most 4096 px tall. Avoid animation and transparency.', 'Выберите фото 9:16 в JPEG, PNG или WebP до 4 МиБ, шириной от 720 пикселей и высотой до 4096 пикселей. Используйте фото без анимации и прозрачности.'],
    STORY_REFERENCE_INVALID:['Choose a clear portrait of one adult character.', 'Выберите чёткий портрет одного взрослого персонажа.'],
    STORY_IMAGE_FAILED:['Could not prepare the draft. Check the reference before trying again.', 'Не удалось подготовить черновик. Перед новой попыткой проверьте образец.'],
    STORY_IMAGE_REJECTED:['The image did not pass visual checks. Try another reference.', 'Изображение не прошло проверку. Попробуйте другой образец.'],
    STORY_PAUSED:['Story creation and publishing are paused.', 'Создание и публикация историй приостановлены.'],
    STORY_REFRESH_REQUIRED:['Refresh the profile from Telegram first.', 'Сначала обновите данные из Telegram.'],
    STORY_POOL_READ_ONLY:['This pool account is available for viewing only.', 'Профиль аккаунта из пула доступен только для просмотра.'],
    STORY_GENERATION_LIMIT:['The limit of 3 draft attempts in 24 hours was reached.', 'Достигнут лимит в 3 попытки подготовки черновика за 24 часа.'],
    STORY_CADENCE:['Please wait for the next story window.', 'С момента последней публикации прошло слишком мало времени.'],
    STORY_BUSY:['Another operation is in progress.', 'Другая операция ещё выполняется.'],
    STORY_DRAFT_CHANGED:['The draft changed. Check the new preview.', 'Черновик изменился. Проверьте новый вариант.'],
    STORY_NO_PHOTO:['No current avatar available. Add a portrait in Telegram and refresh.', 'Нет доступного аватара. Добавьте портрет в Telegram и обновите данные.'],
  };

  function mount(root, {projectId, active, date, tr, esc}) {
    const base = `/customer/workspace/${encodeURIComponent(projectId)}/telegram/visual-stories`;
    const choices = new Map();
    const pending = row => row.generating || row.draft?.status === 'SENDING';
    let profiles = [], request, timer, disposed = false;
    const visible = () => !disposed && active() && root.isConnected;
    const problem = code => Object.hasOwn(messages, code) ? tr(...messages[code])
      : tr('Could not verify story availability. Refresh the profile.', 'Не удалось проверить доступность историй. Обновите профиль.');
    // Render only same-project, same-account, immutable image endpoints.
    const key = value => typeof value === 'string' && /^[a-zA-Z0-9_-]+$/.test(value);
    const validMedia = (row, item) => key(item.id) && item.url === `${base}/${row.id}/images/${item.id}`;
    const valid = row => row && key(row.id) &&
      ['PRIMARY', 'POOL'].includes(row.role) && Array.isArray(row.photos) &&
      row.photos.every(photo => validMedia(row, photo)) &&
      (!row.draft || (key(row.draft.photo_id) && key(row.draft.fingerprint) && validMedia(row, row.draft))) &&
      Array.isArray(row.history) && row.history.every(item => validMedia(row, item));

    const portrait = row => row.photos.find(p => p.id === (row.draft?.photo_id || choices.get(row.id) || row.reference_id))
      || (!row.draft && row.photos[0]);
    const title = row => row.display_name || (row.username ? '@' + row.username : tr('Telegram account', 'Аккаунт Telegram'));
    const stamp = value => esc(date(value));
    const button = (action, label, style = '') =>
      `<button type="button" class="story-btn ${style}" data-story-action="${action}">${label}</button>`;
    const preview = (url, alt, kind) => `<img class="story-${kind}" data-story-preview src="${esc(url)}" alt="${esc(alt)}">`;
    const confirm = (action, consent, label) => `
      <label class="story-consent"><input type="checkbox" data-consent-for="${action}" autocomplete="off" disabled>${consent}</label>
      <button type="button" class="story-btn primary" data-story-action="${action}" disabled>${label}</button>`;

    const uploadOption = () => `
      <details class="story-upload">
        <summary>${tr('Use a photo you already have','У меня есть готовое фото')}</summary>
        <p>${tr('Keep this photo and check it against the portrait. Only you will see the draft.',
          'Проверим готовое фото по выбранному портрету. Черновик увидите только вы.')}</p>
        <label>${tr('Vertical photo · 9:16 · JPEG, PNG or WebP · up to 4 MiB',
          'Вертикальное фото · 9:16 · JPEG, PNG или WebP · до 4 МиБ')}
          <input type="file" accept="image/jpeg,image/png,image/webp" autocomplete="off">
        </label>
        <figure></figure><p role="alert" hidden></p>
        ${confirm('review-photo',
          tr('I have permission to use both photos. Send this photo and the selected portrait to OpenAI for a paid check.',
            'У меня есть права на оба фото. Разрешаю передать готовое фото и выбранный портрет в OpenAI для платной проверки.'),
          tr('Check photo', 'Проверить фото'))}
      </details>`;

    function gallery(row) {
      if (!row.photos.length) return '';
      const selected = portrait(row);
      const locked = !!row.draft || pending(row);
      const reference = row.role === 'PRIMARY' && selected && !row.generating;
      return `<section class="story-gallery">
        <h4>${tr('Profile photos', 'Фото профиля')} · ${row.photos.length}</h4>
        <div class="story-thumbs">${row.photos.map((p, index) => {
          const name = p.id !== row.avatar_id ? tr(`Profile photo ${index+1}`, `Фото профиля ${index+1}`) : tr('Current avatar','Текущий аватар');
          return `<button type="button" data-photo="${index}" ${p.id === row.avatar_id ? 'data-avatar' : ''} aria-pressed="${p === selected}"
            aria-label="${name}" title="${name}" ${locked ? 'disabled' : ''}>
            <img src="${esc(p.url)}" alt="${name}">
          </button>`;
        }).join('')}</div>
        ${selected ? `<figure>${preview(selected.url,title(row),'portrait')}
          <figcaption>${[reference && tr('Story reference','Образец для истории'),
            selected.id === row.avatar_id && tr('Current avatar','Текущий аватар')].filter(Boolean).join(' · ')}</figcaption></figure>` : ''}
      </section>`;
    }

    function story(row) {
      if (row.role === 'POOL') return '';
      const draft = row.draft;
      const ref = portrait(row);
      const ready = row.checked_at && row.photos.some(p => p.id === row.avatar_id) && ref && !row.blocker;
      const next = row.next_at && Date.parse(row.next_at) > Date.now() ?
        `<p class="story-next">${tr('Next check from','Следующая проверка не раньше')} ${stamp(row.next_at)}</p>` : '';
      const notice = row.blocker || row.last_error;
      let content = '';
      if (pending(row)) {
        content = `<p role="status" class="story-progress">${row.generating ?
          tr('Preparing your draft. This can take several minutes.', 'Готовим черновик. Это может занять несколько минут.') :
          tr('Waiting for Telegram to confirm publication.', 'Ждём подтверждения публикации от Telegram.')}</p>`;
      } else if (draft && draft.status !== 'DRAFT') {
        content = `<p role="alert">${problem('STORY_UNCONFIRMED')}</p>` + next;
        if (draft.status === 'UNKNOWN' && row.can_dismiss === true) {
          content += `<p>${tr('Dismiss only after checking Telegram. The photo will not be sent again or removed from Telegram.',
            'Снимите блокировку только после проверки Telegram. Партизан не отправит фото повторно и не удалит его из Telegram.')}</p>`;
          content += button('discard', tr('I checked Telegram · Dismiss', 'Telegram проверен · Закрыть черновик'));
        }
      } else {
        if (notice) content += `<p class="story-note">${problem(notice)}</p>`;
        content += next;
        if (draft) {
          if (ready && row.can_publish === true) content += confirm('publish',
            tr(`I checked the likeness and absence of text. Share this exact photo publicly from ${esc(title(row))} for 24 hours.`,
               `Внешность совпадает, текста нет. Разрешаю показать именно это фото всем на 24 часа от имени ${esc(title(row))}.`),
            tr('Publish story', 'Опубликовать историю'));
          content += button('discard', tr('Discard draft','Удалить черновик'),'quiet');
        } else if (ready && row.can_generate === true) {
          content += `<div class="story-generate"><p>${tr('Pick a portrait as the reference. The draft will be private, with no text or caption.',
            'Выберите портрет как образец. Черновик будет виден только вам, без надписи и подписи.')}</p>`;
          content += confirm('generate',
            tr('I have permission to use the selected photo and agree to send it to OpenAI for paid generation.',
               'У меня есть право использовать выбранное фото. Разрешаю передать его в OpenAI для платной генерации.'),
            tr('Create a draft', 'Создать черновик')) + '</div>' + uploadOption();
        }
      }
      return `<section class="story-compose">
        <h4>${draft ? tr('Review story','Проверка истории') : tr('New story','Новая история')}</h4>
        ${draft ? `<figure>${preview(draft.url,tr('Story preview','Предпросмотр истории'),'draft')}
          <figcaption>${stamp(draft.created_at)}</figcaption></figure>` : ''}
        ${content}
        <p class="story-small">${tr('Partizan waits 72 hours between stories, with up to 3 in 7 days and 10 in 30 days. Telegram can apply stricter limits.',
          'Интервал в Партизане от 72 часов, максимум 3 истории за 7 дней и 10 за 30 дней. У Telegram могут быть дополнительные ограничения.')}</p>
      </section>`;
    }

    function cardMarkup(row, index) {
      const pool = row.role === 'POOL';
      const bio = row.checked_at
        ? row.about || tr('No bio in Telegram.', 'В Telegram описание не заполнено.')
        : tr('Refresh to see this account’s bio and photos from Telegram.', 'Обновите данные, чтобы увидеть описание и фотографии из Telegram.');
      return `<article class="story-card" data-story-account="${index}">
        <header>
          <div>
            <span>${pool ? tr('Account pool · View only','Аккаунт из пула · Только просмотр') : tr('Publishing account','Аккаунт для публикаций')}</span>
            <h3 dir="auto">${esc(title(row))}${row.username && row.display_name ? ` <small>@${esc(row.username)}</small>` : ''}</h3>
          </div>
          ${pending(row) ? '' : button('refresh',tr('Refresh from Telegram','Обновить из Telegram'))}
        </header>
        <p class="story-bio" dir="auto">${esc(bio)}</p>
        ${row.checked_at ? `<p class="story-small">${tr('Checked','Проверено')} ${stamp(row.checked_at)}</p>` : ''}
        ${pool && row.checked_at && !row.photos.length ? `<p>${tr('No photos found.', 'Фотографий нет.')}</p>` : ''}
        <div class="story-grid">${gallery(row)}${story(row)}</div>
        <p role="alert" class="story-media-error" hidden>${tr('Could not load a photo. Refresh the profile.', 'Не удалось загрузить фото. Обновите профиль.')}</p>
        ${row.history.length ? `<details><summary>${tr('Recent published stories','Последние опубликованные истории')} · ${row.history.length}</summary>
          <div class="story-history">${row.history.map(item => `<figure>
            <img loading="lazy" src="${esc(item.url)}" alt="${tr('Published story','Опубликованная история')}">
            <figcaption>${stamp(item.published_at)}</figcaption></figure>`).join('')}</div>
        </details>` : ''}
      </article>`;
    }

    function sync(card) {
      const ready = [...card.querySelectorAll('[data-story-preview]')].every(img => img.complete && img.naturalWidth > 0);
      const upload = card.querySelector('.story-upload');
      card.querySelectorAll('[data-consent-for]').forEach(box => {
        const action = box.dataset.consentFor;
        const enabled = ready && (action === 'review-photo' ?
          upload.open && !!upload.querySelector('img[data-validated]') : !upload?.open);
        box.disabled = !enabled;
        if (!enabled) box.checked = false;
        card.querySelector(`[data-story-action="${action}"]`).disabled = !enabled || !box.checked;
      });
    }

    function selectFile(input) {
      const upload = input.closest('.story-upload');
      const card = upload.closest('.story-card');
      const frame = upload.querySelector('figure');
      const warning = upload.querySelector('[role=alert]');
      frame.replaceChildren();
      warning.hidden = true;
      sync(card);
      const file = input.files[0];
      if (!file || !upload.open) return;
      // Keep bytes in this preview only. A changed file or detached card invalidates late reads.
      const img = document.createElement('img');
      const current = () => visible() && upload.open && frame.contains(img);
      const invalid = () => {
        if (!current()) return;
        frame.replaceChildren();
        warning.textContent = problem('STORY_PHOTO_INVALID');
        warning.hidden = false;
        sync(card);
      };
      img.alt = tr('Selected photo', 'Выбранное фото');
      img.className = 'story-draft';
      frame.append(img);
      if (!['image/jpeg','image/png','image/webp'].includes(file.type) || !file.size || file.size > 4 * 1024 * 1024) return invalid();
      img.onload = () => {
        if (!current()) return;
        const {naturalWidth:w, naturalHeight:h} = img;
        if (w < 720 || !h || h > 4096 || Math.abs(16*w - 9*h) > 0.01 * 9*h) return invalid();
        img.dataset.validated = 'true';
        sync(card);
      };
      const reader = new FileReader();
      reader.onload = () => { if (current()) img.src = reader.result; };
      img.onerror = reader.onerror = invalid;
      reader.readAsDataURL(file);
    }
    function render() {
      root.innerHTML = profiles.length ?
        profiles.map(cardMarkup).join('') :
        `<p>${tr('Connect a Telegram account to view profiles.', 'Подключите аккаунт Telegram, чтобы видеть профили.')}</p>`;
      root.querySelectorAll('.story-card').forEach(sync);
    }
    function media(event) {
      const card = event.target.closest('.story-card');
      if (!card || !visible() || event.target.closest('.story-upload')) return;
      if (event.type === 'error') card.querySelector('.story-media-error').hidden = false;
      sync(card);
    }

    // GET never starts generation. A lost mutation response must never trigger a repeated POST.
    async function load(action = '', body, polling = false, warning = '') {
      if (request || !visible()) return;
      clearTimeout(timer);
      request = new AbortController();
      let recheck = '';
      const timeout = setTimeout(() => request.abort(), action === 'publish' ? 120000 : 60000);
      if (!polling) {
        const progress = {
          refresh:tr('Reading Telegram profiles…','Читаем данные из Telegram…'),
          generate:tr('Checking availability…','Проверяем доступность…'),
          'review-photo':tr('Checking your photo…','Проверяем ваше фото…'),
          publish:tr('Publishing story…','Публикуем историю…'),
          discard:tr('Discarding draft…','Удаляем черновик…'),
        };
        root.innerHTML = `<p class="story-status" role="status">${progress[action] || tr('Loading profiles…','Загружаем профили…')}</p>`;
      }
      try {
        const response = await fetch(base + (action ? '/' + action : ''), {
          method:action ? 'POST' : 'GET', mode:'same-origin', credentials:'same-origin', cache:'no-store',
          redirect:'error', signal:request.signal, headers:{
            'X-Partizan-Story':'1', Accept:'application/json', 'Content-Type':'application/json',
          }, body:body ? JSON.stringify(body) : undefined,
        });
        const data = await response.json();
        if (!visible()) return;
        if (!response.ok) {
          if ([401,403,404].includes(response.status)) {
            root.textContent = tr('Access unavailable. Reload the workspace.', 'Нет доступа. Обновите страницу кабинета.');
            return;
          }
          throw Object.assign(new Error(), {code:data?.detail?.code});
        }
        if (data?.project_id !== projectId || !Array.isArray(data.profiles) || !data.profiles.every(valid)) throw new Error();
        const changed = !polling || JSON.stringify(profiles) !== JSON.stringify(data.profiles);
        profiles = data.profiles;
        if (body && action !== 'generate' && action !== 'review-photo') choices.delete(body.profile_id);
        if (changed) render();
        if (warning) {
          const message = document.createElement('p');
          message.setAttribute('role', 'alert');
          message.textContent = warning;
          root.prepend(message);
        }
        if (action === 'publish' && profiles.some(row => row.id === body.profile_id &&
            row.history.some(item => item.id === body.draft_id))) {
          const confirmation = document.createElement('p');
          confirmation.className = 'story-success';
          confirmation.setAttribute('role','status');
          confirmation.textContent = tr('Story published on Telegram for 24 hours.', 'История опубликована в Telegram на 24 часа.');
          root.prepend(confirmation);
        }
        if (profiles.some(pending)) timer = setTimeout(() => load('', undefined, true), 5000);
      } catch (error) {
        if (!visible()) return;
        const explanation = error.code ? problem(error.code) : (action === 'publish' ?
          problem('STORY_UNCONFIRMED') : tr('Could not verify the current status.', 'Не удалось проверить текущий статус.'));
        if (action) recheck = explanation;
        else root.innerHTML = `<p role="alert">${esc(warning || explanation)}</p>${button('reload',tr('Check status','Проверить статус'))}`;
      } finally {
        clearTimeout(timeout);
        request = null;
        if (recheck && visible()) load('', undefined, false, recheck);
      }
    }

    root.addEventListener('click', event => {
      const control = event.target.closest('button');
      if (!control || control.disabled || request || !visible()) return;
      const action = control.dataset.storyAction;
      if (action === 'reload') return load();
      const card = control.closest('.story-card');
      const row = profiles[card?.dataset.storyAccount];
      if (!row || pending(row)) return;
      const payload = {profile_id:row.id};
      if (action === 'refresh') return load(action,payload);
      if (control.hasAttribute('data-photo') && !row.draft) {
        const selected = row.photos[control.dataset.photo];
        if (!selected) return;
        choices.set(row.id,selected.id);
        const history = card.querySelector(':scope > details')?.open;
        const index = Number(card.dataset.storyAccount);
        card.outerHTML = cardMarkup(row,index);
        const now = root.querySelectorAll('.story-card')[index];
        if (history) now.querySelector(':scope > details').open = true;
        sync(now);
        now.querySelector('[aria-pressed=true]')?.focus({preventScroll:true});
        return;
      }
      if (row.role !== 'PRIMARY') return;
      const draft = row.draft;
      const dismiss = action === 'discard' && draft?.status === 'UNKNOWN' && row.can_dismiss === true;
      if (draft?.status === 'DRAFT' || dismiss) Object.assign(payload, {draft_id:draft.id, fingerprint:draft.fingerprint});
      if (action === 'discard' && payload.draft_id) return load(action,payload);
      sync(card);
      if (control.disabled || !card.querySelector(`[data-consent-for="${action}"]:checked`)) return;
      if (!draft && !row.blocker && row.can_generate === true && portrait(row)) {
        payload.photo_id = portrait(row).id;
        if (action === 'generate') return load(action,{...payload, confirm_generation:true});
        if (action === 'review-photo') {
          const image = card.querySelector('.story-upload[open] img[data-validated]');
          if (image) return load(action,{...payload, confirm_review:true, content_base64:image.src.split(',')[1]});
        }
      }
      if (action === 'publish' && payload.draft_id && row.can_publish === true) {
        return load(action,{...payload, confirm_publish:true});
      }
    });
    root.addEventListener('toggle',event => {
      const upload = event.target;
      if (!upload.matches('.story-upload')) return;
      if (!upload.open) {
        upload.querySelector('input[type=file]').value = '';
        upload.querySelector('figure').replaceChildren();
        upload.querySelector('[role=alert]').hidden = true;
      }
      sync(upload.closest('.story-card'));
    },true);
    root.addEventListener('change',event => {
      if (event.target.matches('.story-upload input[type=file]')) selectFile(event.target);
      if (event.target.matches('.story-consent input')) sync(event.target.closest('.story-card'));
    });
    root.addEventListener('load',media,true);
    root.addEventListener('error',media,true);
    load();
    return () => {
      disposed = true;
      clearTimeout(timer);
      request?.abort();
      root.replaceChildren();
    };
  }
  window.PartizanStories = {mount};
})();
