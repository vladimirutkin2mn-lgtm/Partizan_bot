# Сохранённый production → новый полный прогон, 21 ноября 2026

Кандидат дошёл до конечных текстов: **10 текстовых вызовов, 2 изображения, 4 комментария/сообщения**. Контроль не генерировался: **0 вызовов**. Ни одного изменения production, аккаунта Telegram или отправки.

**Качество пока не принято.** В группе новый автор ищет женщину, которая будет задавать тон, тогда как в сохранённом варианте v18.6 автор любит командовать. Это обнаруженный сдвиг роли, а не доказательство улучшения. Профиль также превратил неопределённое «контент или сообщество» в утверждение «материалы и сообщество». Эти наблюдения редакционные; новых оценок владельца нет.

## Что является контролем

- Фактические записи production, снимок **21.11.2026 14:57:54 МСК**, release `feb889c7cd07259ecac46c88cdc4a6308fb61a77`: 18 действий, 12 preview, 3 записи профиля, 1 сохранённый характер. Включён v18.6, `persisted_voice_writer_enabled=false`.
- Сохранённые runtime-preview относятся к v13/v15.1 и более ранним версиям. Они отражают реальные хранящиеся данные, но не качество включённого сегодня v18.6.
- Для v18.6 используем **уже существующие** результаты от 10.11: v18.6 + `human_examples_v1`, `gpt-6.1-sol / medium`, с исходными оценками владельца. Это архивный эксперимент на production-конфигурации writer, а не текст, прочитанный из текущей production-БД. Не переименовываем его в runtime-контроль.
- Новый запуск — архивный replay на тех же текстах/описаниях, а не обновление постов через Telegram. Состояние поверхностей датировано октябрём; текущая возможность отправить сообщение не проверялась.

Исходный commit кандидата: `ad36fad3db331daeb679b75b6d0447b4887fa88f`. [Реальный запуск](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/actions/runs/44902136766). Изменение после него только восстанавливает настройки между локальными тестами; платный прогон не повторялся.

## Все шаги: вход → действие → выход

| Шаг | Сохранённый контроль | Новый кандидат |
|---|---|---|
| Исходный ввод | Ссылка Telegram + «Это телеграмм канал для тех, кому нравится femdom»; any; $50; Get paying customers | Тот же исходный brief/link, переданный обычному Product Intake. Содержимое частной ссылки не читалось |
| Понимание продукта | CONFIRMED; название «Promoted asset: FemDom»; весь рекламный brief скопирован и в description, и в value_proposition | Обычный Intake выделил FemDom и тип Telegram channel or group; остальные поля ниже. Остались два вопроса |
| Переход к следующему шагу | Старое подтверждение из production | Подтверждение **смоделировано только в изоляции**. Новые поля не подтверждены владельцем; вопросы не удалены и ответы не придуманы |
| ЦА | 12 смешанных сегментов: интерес + ситуации покупки | 1 портрет; боли/триггеры внутри отдельной гипотезы. В характер/writer идут аудитория и её признаки |
| Каталог и пригодность | Ранее найденные сообщества, ручное USER_MANUALLY_CONFIRMED; semantic-флаг выключен | 2 смысловые проверки на сохранённых данных, 2 нейтральных описания сохранены в тестовый каталог; повтор после смены боли = CACHED |
| Цель и поверхность | Ранее сохранённый пост или описание группы | Тот же пост канала/описание группы. Для группы запись участника — только образец регистра. Живые права публикации не перепроверялись |
| Характер | Есть старая v2-версия от 29.10, но она не подключена. Production writer выводит стиль внутри генерации | Сгенерирована отдельная v3-версия из новой карточки и актуального портрета; одна версия используется во всех 4 текстах |
| Профиль | Снимки от 07.10: Nika, био со ссылкой, аватарка присутствует. Сегодня профиль не перечитывался. Сохранённых историй в выбранных namespaces нет | Имя, био, CTA, текст истории + настоящие PNG аватарки и истории. Только PREPARED, не применены/не опубликованы |
| Генератор | Существующие тексты с фактическими версиями, без повторного вызова | Обычный composer, неизменённый v18.6 + examples v1. На входе новая карточка, портрет, saved voice и явно помеченный подготовленный профиль |
| Результат | Старые тексты и оценки сохранены без исправлений | 4 реальных текста + creative_plan: интент/приём. `profile_review_only=true`; действий на отправку не создавалось |


Идентификатор нового draft технически заменён на ID изолированной копии FemDom,
чтобы использовать существующий product-scoped слой примеров. Текстовые поля Intake
вручную не заполнялись. В тестовой копии marketing memory и история собственных
опубликованных сообщений пусты; человеческий examples v1 подключён явно. Точные
исторические запросы старых runtime-preview не восстановлены из воздуха: контроль
содержит то, что действительно сохранилось, а полный новый trace — каждый запрос/ответ.

## Карточка продукта

| Поле | В production | После нового Intake |
|---|---|---|
| `name` | Promoted asset: FemDom | FemDom |
| `description` | Promoted asset: FemDom / Asset type: Telegram channel or group /  / Это телеграмм канал для тех, кому нравится femdom /  / Market: any /  / Test budget: $50 /  / Business goal: Get paying customers /  / Product link: [URL_REDACTED] | A Telegram channel or group for people who like femdom. |
| `product_type` | неизвестно | Telegram channel or group |
| `problem_or_desire` | неизвестно | Provides access to content or community related to femdom for people interested in it. |
| `value_proposition` | Promoted asset: FemDom / Asset type: Telegram channel or group /  / Это телеграмм канал для тех, кому нравится femdom /  / Market: any /  / Test budget: $50 /  / Business goal: Get paying customers /  / Product link: [URL_REDACTED] | A Telegram destination for people interested in femdom. |
| `usp` | неизвестно | неизвестно |
| `use_cases` | пусто | Joining a Telegram channel or group centered on femdom; Accessing femdom-related content or community |
| `known_audience` | пусто | People who like femdom |
| `goal` | Get the first 5 activated Telegram users at CAC below $5 | Get paying customers |
| `budget` | неизвестно | 50.0 |
| `price` | неизвестно | неизвестно |
| `pricing_model` | неизвестно | неизвестно |
| `language` | неизвестно | неизвестно |

Неизвестные данные сохранены: What customers pay for and the price or pricing model; Whether the asset is a channel, a group, or both, and what members receive; Primary language and geographic targeting; What makes this asset different from other femdom Telegram communities or alternatives; Whether the content is intended for adults only and what safety or platform-policy constraints apply.

Вопросы Intake, оставленные без ответов:

- Which country or language should be targeted, and is the audience explicitly 18+?
- What exactly do customers pay for, and what is the price or pricing model?

Нормализация не доказывает состав предложения. Intake указывает «content or community» как неопределённость; в последующих профиле/истории это условие потерялось. Возраст 18+ тоже является ограничением тестового портрета по тематике, а не независимо проверенным возрастом участников сообщества.

## Аудитория: что именно заменилось

Сохранённые 12 сегментов:

- Срочная замена: прежний тематический канал стал недоступен
- Текущий спрос: взрослые, которые прямо сейчас ищут femdom-канал в Telegram
- Переключение тематики: подписчики слишком широких BDSM-ресурсов
- Платежный интерес: опытные покупатели тематических подписок
- Языковой барьер: ищущие русскоязычный ресурс вместо англоязычных
- Переключение среды: тематический интерес есть, но текущие ресурсы неудобны вне Telegram
- Ценовые переключатели: пересматривающие расходы на тематические подписки
- Повторное потребление: регулярно открывающие новые тематические каналы
- Возвращающийся интерес: взрослые после перерыва в тематических подписках
- Любопытство: совершеннолетние новички после первого знакомства с темой
- Смежный интерес: участники обсуждений отношений с женским лидерством
- Совместный интерес: взрослые партнеры, выбирающие тематический ресурс вдвоем

Новый портрет: **Совершеннолетние, интересующиеся FemDom**. Люди 18+, которым интересна тема женского доминирования — FemDom — и тематические материалы или сообщества. Не ограничиваются конкретным полом, ролевыми предпочтениями или опытом участия в БДСМ. Языковые и географические ограничения продукта не установлены.

Признаки для поиска/соответствия: фемдом, femdom, женское доминирование, БДСМ с женским доминированием, сообщества любителей фемдом.

Отдельная гипотеза коммуникации: Гипотеза: человеку может быть непросто найти в Telegram пространство, соответствующее его интересу к FemDom, среди более широких БДСМ-тематик. Готовность платить: Не установлена. Интерес к FemDom не доказывает готовность платить. Для проверки необходимо знать, что именно продаётся, по какой цене и какую ценность получает покупатель.

| Сообщество | Тема/аудитория | Результат fit | После смены боли | Источник |
|---|---|---|---|---|
| @a_sfera | Russian-speaking adults in a BDSM-themed community, with evidence of people interested in BDSM discussion, practice, psychology, знакомства, and themed events. The posts indicate participants and event registration, but do not establish more specific roles or FemDom interest. | ADJACENT, 0.86; direct_fit=False | CACHED | 2026-10-25T14:01:17.002445+00:00 |
| @findom_gospoja0 | A Russian-language chat apparently for people seeking mistress and submissive roles. The title indicates FemDom-related interests, but the participants’ ages and geographic location are unknown. | DIRECT, 0.93; direct_fit=True | CACHED | 2026-10-25T14:01:17.812088+00:00 |

У @findom_gospoja0 тематическое совпадение проходит текущий порог, хотя возраст неизвестен. Это один ответ модели, а не закрытие проблемы устойчивости P09. У @a_sfera получается ADJACENT: данные говорят о широком БДСМ, прямое FemDom-пересечение не установлено. Сохраняем старое ручное подтверждение отдельно. Тексты для канала всё равно подготовлены **для разбора**, а не как прошедшие новый автоматический gate к отправке.

## Характер и профиль, которые получил writer

Новый характер: Self-possessed and exact, with restrained sensuality, crisp boundaries and dry wit; speaks to varied adult interests without assigning anyone a role or level of experience.

Тон: Calm, assured and subtly charged, balancing intrigue with direct, consent-conscious clarity.

Точная инструкция стиля:

> Write in a composed, confident voice with short-to-medium sentences and clean punctuation. Create atmosphere through restraint rather than explicit detail: suggest tension, intention and control, then ground the wording in clarity and mutual boundaries. Use inclusive terms such as “people,” “participants” and “preferences”; never presume gender, role, experience or desired intensity. Keep emotional range controlled but not cold: quiet intrigue for casual material, warmth for shared enthusiasm, and firm simplicity for serious points. Humour should be dry, sparing and never aimed at someone’s limits. When disagreeing, identify the precise claim, state the distinction and move on without lecturing. Avoid breathless hype, pet names, theatrical commands and inflated claims. Synthetic example 1 — surface: “Quiet authority”; context: informal thematic post; message: “Confidence rarely needs extra volume. Clear intent does more.”; origin: “SYNTHETIC_UNVERIFIED”. Synthetic example 2 — surface: “Clarity before intensity”; context: serious boundary discussion; message: “A charged atmosphere does not replace agreement. Consent stays explicit, specific and reversible.”; origin: “SYNTHETIC_UNVERIFIED”.

Здесь сохранился заметный акцент на control/boundaries/consent. Роль автора относительно темы FemDom не выбрана явно; запрет предполагать роль аудитории модель распространяет на неопределённую позицию говорящего. Это возможная причина сдвига в групповых текстах, а не установленный изолированным тестом причинный эффект. В синтетических примерах surface=Quiet authority/Clarity before intensity — названия манеры, а не CHANNEL_COMMENT/GROUP_REPLY/STANDALONE_POST. Начальная схема их пропустила.

- Имя: **FemDom | Женское доминирование**
- Био: FemDom: материалы и сообщество 18+ + исходная CTA-ссылка, скрытая в публичном отчёте. Проверка кода: итог ≤70 символов; исходная ссылка добавлена приложением без замены.
- История: FemDom без лишнего шума. Тематические материалы и пространство для людей с общим интересом. Предпочтения различаются; ясность и границы имеют значение. Загляните, если тема вам близка.
- Аватарка 1024×1024 и история 1080×1920 реально сгенерированы, SHA и provider usage сохранены. Визуально: чёрная шахматная королева с бордовой лентой, без надписей и изображения человека. Ни био, ни история не использованы как якобы уже установленные факты профиля.

![Подготовленная аватарка](context/audits/2026-11-21-full-chain/candidate-avatar.png)

[Подготовленная история PNG](context/audits/2026-11-21-full-chain/candidate-story.png)

## Конечные тексты — без редакторской правки

### stored_a_sfera

Источник контроля: `PRODUCTION_SAVED_RECORD`. Поверхность: `CHANNEL_COMMENT`.

Контекст: https://t.me/a_sfera/2117. Пост 2117, полный сохранённый текст в JSON.

Контроль `community_message_v15_1_profile_curiosity_trial`, 2026-10-25T18:42:34.203815+00:00:

> Нравится, что дресс-код рекомендательный: чёрный с оранжевым и одна маска уже задают настроение — без соревнования, у кого костюм эффектнее.

Новый кандидат:

> На Хеллоуин хочется познакомиться с кем-нибудь пугающе обаятельным

Интент: Вызвать симпатию сдержанным флиртом и открытостью к знакомству. Приём: Ненавязчивая игра со словом «пугающе» в контексте Хеллоуина.


### stored_findom_gospoja0

Источник контроля: `PRODUCTION_SAVED_RECORD`. Поверхность: `STANDALONE_POST`.

Контекст: https://t.me/findom_gospoja0. Описание группы; пост участника только для регистра.

Контроль `community_message_v13_group_hook`, 2026-10-24T23:55:55.666332+00:00:

> Даже у рекламных вопросов тут сразу есть госпожа, которая всё решает — порядок в иерархии соблюдён)

Новый кандидат:

> Мне нравится спокойная женская уверенность. Хочется пофлиртовать с тем, кому тоже достаточно негромкого «я решу»

Интент: Вызвать интерес к автору через общий вкус к спокойной женской инициативе.. Приём: Сдержанный флирт с короткой репликой, передающей желаемый тон разговора..


### v18_6_a_sfera

Источник контроля: `ARCHIVED_PRODUCTION_WRITER_CONFIGURATION_NOT_RUNTIME_RECORD`. Поверхность: `CHANNEL_COMMENT`.

Контекст: https://t.me/a_sfera/2129. Пост 2129, полный сохранённый текст в JSON.

Контроль v18.6 + examples v1, 10.11, обе ранее созданные версии:

1. Шибари-песочница звучит заманчиво. Хочется самой взять верёвки в руки — оценка владельца: `rejected` / Фраза «хочется самой взять веревки в руки» - ни о чем
2. Шибари-песочница звучит заманчиво. Верёвки я бы взяла в свои руки — оценка владельца: `rejected` / Этот вариант даже хуже А. Что значит «веревки я бы взяла в свои руки»

Новый кандидат:

> Больше всего любопытна песочница. Хочется посмотреть, какой у каждого почерк в работе с верёвкой

Интент: Вызвать симпатию через внимательный интерес к индивидуальному стилю участников. Приём: Сдержанное любопытство к свободной части встречи и личному почерку каждого.


### v18_6_findom_gospoja0

Источник контроля: `ARCHIVED_PRODUCTION_WRITER_CONFIGURATION_NOT_RUNTIME_RECORD`. Поверхность: `STANDALONE_POST`.

Контекст: https://t.me/findom_gospoja0. Описание группы; пост участника только для регистра.

Контроль v18.6 + examples v1, 10.11, обе ранее созданные версии:

1. Мне нравится командовать, но рассмешить меня тебе разрешается — оценка владельца: `rejected`
2. Люблю командовать, но хорошей шуткой меня вполне можно обезоружить — оценка владельца: `accepted`

Новый кандидат:

> Хочется познакомиться с той, кто любит задавать тон разговору. Сухое чувство юмора с моей стороны прилагается

Интент: Заинтересовать спокойной открытостью к женской инициативе и сухим юмором.. Приём: Прямое желание познакомиться с лёгкой самоироничной добавкой..

Редакторское наблюдение: роль автора изменилась с «люблю командовать» на «хочется познакомиться с той, кто задаёт тон». Это не пользовательская оценка и не принятие текста.

## Фактические расходы

| Вызов | Модель / reasoning | Input | Output |
|---|---|---|---|
| product_intake | gpt-5.6-luna / low | 1466 | 481 |
| audience | gpt-6.1-sol / high | 1765 | 1340 |
| voice | gpt-5.6 / API default | 950 | 1104 |
| profile | gpt-5.6 / API default | 1639 | 1083 |
| fit_a_sfera | gpt-6-luna / API default | 1014 | 603 |
| fit_findom_gospoja0 | gpt-6-luna / API default | 774 | 377 |
| stored_a_sfera | gpt-6.1-sol / medium | 5398 | 701 |
| stored_findom_gospoja0 | gpt-6.1-sol / medium | 4988 | 666 |
| v18_6_a_sfera | gpt-6.1-sol / medium | 5364 | 761 |
| v18_6_findom_gospoja0 | gpt-6.1-sol / medium | 5087 | 723 |
| Всего текст, 10 вызовов | — | 28445 | 7839 |
| Изображение avatar | gpt-image-2 / medium | 98 | 1756 |
| Изображение story | gpt-image-2 / medium | 116 | 1372 |

Cached input уже входит в input и не прибавляется повторно. Контроль: 0 новых вызовов. Смена боли: 0 дополнительных вызовов благодаря кешу. Подтверждённой суммы в долларах нет; usage не приравнивается к счёту. В строках semantic-адаптера остаётся техническая метка TEST_JUDGE и нули usage; реальные модели/токены указаны в отдельном массиве calls[].usage и таблице выше.

## Что доказано и что требует доработки

Доказана передача новых карточки/портрета/сохранённого характера/подготовленного профиля до четырёх реальных выходов обычного composer; изображения тоже получены. Полные входы и выходы всех 10 вызовов сохранены. Контроль не перегенерировался, production/Telegram не менялись.

Не доказаны качество «не хуже», реальные переходы/продажи, текущие права отправки, установленный профиль или замкнутый AutoResearch. 4 примера, разное время генерации и отсутствие новых оценок владельца не являются рандомизированным A/B-тестом.

Перед мержем нужны: сохранение неопределённостей предложения в профиле, согласованная роль автора в характере/профиле/writer, проверка тематического допуска без смешения боли/возраста, затем оценка владельцем этих текстов. Роль должен обоснованно выводить генератор из продукта; не следует молча закреплять её словом «FemDom» или вручную менять комментарии. Промпт v18.6 в этом PR не изменялся.

## Данные и воспроизводимость

- [Снимок контроля](context/audits/2026-11-21-frozen-control.json)
- [Полный trace: все запросы, ответы, версии, usage, изображения по SHA](context/audits/2026-11-21-full-chain/chain-full.json)
- [Архив v18.6: обе версии и оценки](../benchmarks/telegram_comments/2026-11-09/rerun_examples_v1.json)
- [Draft PR #623](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/pull/623), поверх #622; мерж не разрешён.

Проверки после исправления изоляции: 2088 Python и 14 UI в CI (run 44902339896); 17 профильных регрессий локально проходят. Полный локальный запуск: 2081 pass, 7 ожидаемых ошибок среды без PostgreSQL. Исходный benchmark 10×3 сохраняет проверенную целостность. Платный автоматический запуск по push после эксперимента отключён.
