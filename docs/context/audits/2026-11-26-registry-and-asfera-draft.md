# Реестр и новый черновик a_sfera — 26.11.2026

## Проверенный production

Релиз `6e8f830b90ab7b1351b260ce1b78eab04ff00d2e` (#630),
26.11.2026 **16:09:57–16:11:26 МСК**.
[Боевой проход](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/actions/runs/45826448723),
аудитный runner commit `284cabcbae9bec863a0bb281adbe8e02b675c12d`.
Это ограниченное выполнение deployed services, не автономный запуск worker:
режим Telegram и Growth Mandate не менялись, отправок/вступлений/нового поиска — 0.
Ранее подготовленный Bizarre /8707 не изменялся; последнее чтение нашло уже /8708.

## Отбор сообществ

| Состояние | До | После |
|---|---:|---:|
| CONFIRMED | 8 | 8 |
| REJECTED | 11 | 15 |
| UNKNOWN | 8 | 4 |

Все 8 подтверждённых читались через `inspect_latest_known` (LATEST_1), без
смысловой переоценки. Все 11 ранее отклонённых отсутствуют в native inspections
и вызовах evaluator. Новые отрицательные решения: priyankamaamtestbook, tginfoen,
freepeopleschedule, sutdvie. Пограничный openjio остался UNKNOWN по кешу ADJACENT.
Поиск новых сообществ не вызывался. Бюджет смысловой оценки текущего UTC-дня:
0 → 10 из 12 разрешённых попыток. Это не 10 успешных вердиктов: ошибки учитываются.
Курсор при изменении списка снова прошёл часть уже прочитанных сообществ;
повторные native reads в этом проходе не выдаются за однократный обход каждого.

Оставшиеся ошибки прочитаны отдельно без LLM/Telegram через
[read-only проверку](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/actions/runs/45827254554)
в **16:14:56 МСК**:

| Сообщество | Категория | Этап |
|---|---|---|
| poiskfanfikov | INVALID_STRUCTURED_OUTPUT | PROVIDER_CALL |
| the_cashout | MISSING_STRUCTURED_OUTPUT | VALIDATE_VERDICT |
| znakomstvachannel | MISSING_STRUCTURED_OUTPUT | VALIDATE_VERDICT |

У всех retryable=false, HTTP status отсутствует. Это закрытые безопасные категории:
нет текстов исключений, ответов API, заголовков и токенов. Они устанавливают проблему
формата/отсутствия structured output, но не объясняют, был ли первопричиной отказ модели,
обрезание ответа или другое поведение провайдера. Эти сообщества остаются UNKNOWN.

## Передача в writer

- Одна canonical карточка a_sfera, свежий target **https://t.me/a_sfera/2148**.
- Штатный publisher preflight: READY, CHANNEL_COMMENT.
- `_generate_exact_play` создал READY play с существующей project identity.
- Штатный portfolio с теми же pending exclusions, что в sweep: содержит a_sfera;
  pending_opportunity_block=false. Все 19 прежних actions/experiments сохранили хеши.
- Обычный deployed `auto_prepare`, без изменения composer/voice/provenance, вызван один раз.
- Создан один Action `35111ef4-a454-4225-9f69-292d36f3550a`, статус PREPARED,
  Experiment `994df438-e69b-4a42-8df3-7991423aadc4`, статус DRAFT.
- Есть creative_plan (интент и приём внимания). Это подтверждает подготовку на #629/#630
  после deploy, но не успешную публикацию и не весь активный worker sweep.

Сохранённый текст, без редакторских изменений:

> Мне нравится идея познакомиться за чаем. И первой заговорить я бы тоже не постеснялась

Пользователь ещё не одобрил отправку этого текста. Качество текста человеком не оценено.
Версия v18.6 не менялась. Поле prompt_version в выбранном action payload отсутствует;
по нему отдельно нельзя доказывать версию фактического промпта.

## Кабинет и исправление интерфейса

Read-only проверка `_community_actions` (тот же DTO, что GET `/community-actions`)
вернула ровно этот action, текст и target в PREPARED/DRAFT; в waiting_approval он есть.
Проверка страницы в браузере остановилась на форме входа: authenticated visual QA
на production не выполнена, и наличие DTO не выдаётся за видимое окно Review.

В deployed JavaScript PREPARED карточка не имеет кнопки, а текст доступен только
в modal для APPROVED. Подготовлено исправление: `View draft` открывает точные
сохранённые target/text сразу. У PREPARED скрыты и отключены publish confirmation
и кнопка отправки; обработчик дополнительно требует APPROVED + CLIENT_OWNED.
Просмотр не одобряет action и не меняет состояние. APPROVED сохраняет прежнюю
отправку с exact target/content и явным флажком. Backend gates не изменены.

Проверки: 17 DOM integration tests, включая PREPARED в MANUAL/CLIENT_OWNED,
экранирование точного текста, отсутствие write requests даже при синтетических
событиях, переход draft preview → approved review и точный publish payload.
Это локальные проверки с mocked transport; выкладка исправления требует отдельного мержа.
