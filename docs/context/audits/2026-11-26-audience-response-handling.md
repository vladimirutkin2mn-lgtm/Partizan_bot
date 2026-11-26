# Обработка ответа audience evaluator — 26.11.2026

## Основание

В [проходе 16:09–16:11 МСК](2026-11-26-registry-and-asfera-draft.md) три UNKNOWN
имели INVALID_STRUCTURED_OUTPUT или MISSING_STRUCTURED_OUTPUT. Старый evaluator
вызывал Responses.parse с общим max_output_tokens=400, без явного reasoning effort.
SDK разбирал JSON до возвращения response; при ValidationError приложение не получало
status/incomplete_details/usage. Пустой output_parsed тоже не различал обрезание и отказ.

400 токенов на рассуждения и JSON — вероятный источник части сбоев, но сырой envelope
старых трёх ответов не сохранён. Их точная первопричина ретроспективно не доказана.
Изучен установленный SDK: Responses.parse вызывает parse_response до возврата response;
parse_response пытается валидировать output_text без отдельного контроля incomplete status.

## Подготовленное изменение

- Responses.create с той же строгой JSON schema. Сначала проверяется envelope,
  затем Pydantic валидирует весь JSON. Даже синтаксически целый JSON в incomplete
  ответе не становится решением об аудитории.
- Отдельные закрытые категории для OUTPUT_LIMIT, MODEL_REFUSAL, INCOMPLETE_RESPONSE,
  RESPONSE_NOT_COMPLETED, MISSING_STRUCTURED_OUTPUT и INVALID_STRUCTURED_OUTPUT.
- В диагностике только status, whitelist incomplete reason, refusal-present boolean
  и числа output/reasoning tokens. Тексты отказов, ответов, исключений и API errors
  не сохраняются в диагностический DTO. Эти поля включены в штатную проекцию отчёта.
- Usage записывается до валидации; невалидный ответ больше не теряет учёт полученных токенов.
- Для семейств reasoning-моделей явно low; для обычных моделей reasoning не передаётся.
  Максимум выхода 1200 вместо 400: потолок стоимости одного ответа повышен, суточный
  лимит 12 резервов не повышен. В реальном проверенном ответе использовано 128 токенов.
- SDK max_retries=0: одна зарезервированная попытка не превращается в три HTTP-запроса
  при 429/5xx. Повтор возможен только следующим обычным вызовом с новым резервом.
- Критерии релевантности, grounding/confidence, промпт audience-interest-v3, fingerprints,
  TTL и reuse положительных/отрицательных решений сохранены. Writer v18.6 не изменён.

Это состояние ветки, не новая версия развёрнутого API/worker.

## Проверка на реальных сохранённых данных

Развёрнутый релиз: `bc535fff9ef5008ce808e901dfdd1799c91af95c` (#631).
В отдельном процессе загружен кандидат evaluator; app source на диске и процессы
API/worker не менялись. Использованы те же сохранённые native сведения и полный
портрет из 12 ICP, без новых Telegram reads. Cache и diagnostics опыта в отдельном
namespace, а резервы — в обычном продуктовом суточном бюджете. force не применялся.
Терминальные registry решения и валидный canonical cache исключаются до платного вызова.

Первый [диагностический запуск](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/actions/runs/45857204794)
в 19:16 МСК остановился из-за ошибки runner: динамический Python module не был
зарегистрирован в sys.modules, поэтому Pydantic не разрешил Literal в schema.
Это локально воспроизведено без API. Один резерв 10→11 занят, запрос к модели
не состоялся; резерв не откатывался. Дополнительно исправлено сравнение handle
без учёта регистра. Runner теперь проверяет построение schema до резервов.

Исправленный [успешный запуск](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/actions/runs/45857494123),
**26.11.2026 19:18:29–19:18:35 МСК**:

| Сообщество | Результат кандидата |
|---|---|
| poiskfanfikov | EVALUATED, ADJACENT, confidence 0.91; direct_fit=false, rejected_fit=true |
| znakomstvachannel | DAILY_CALL_CAP — запрос не отправлялся |
| the_cashout | DAILY_CALL_CAP — запрос не отправлялся |

У poiskfanfikov response completed, refusal=false, incomplete reason отсутствует,
929 input /128 output /0 reasoning tokens. Это модельная оценка, не человеческий
рейтинг качества. Canonical решения не переносились из audit namespace.
Бюджет 11→12/12. Реестр, audience map, opportunity snapshots, actions/experiments,
настройки канала и mandate сохранили контрольные суммы/значения.
Native reads /отправки /вступления = 0/0/0. Изначальные CONFIRMED/REJECTED не оценивались.

После мержа/выкладки нужна обычная проверка оставшихся UNKNOWN при доступном
суточном бюджете. Проверка одного ответа не доказывает устранение всех трёх сбоев;
D05 остаётся открыт до deployed прохода. Никакого обхода cap или автоотправки нет.

## Локальные проверки

108 passed, 1 skipped: real SDK + mock HTTP transport, диагностика, audience/cache,
решения реестра и community-first discovery. Покрыты partial JSON, целый JSON с
incomplete status, отказ, пустой/невалидный/слишком длинный JSON, provider failed,
HTTP 500 без скрытого retry, учёт usage при ошибке и cache/cap. Параметры запроса
проверены для reasoning и обычной модели. Ruff пройден.
