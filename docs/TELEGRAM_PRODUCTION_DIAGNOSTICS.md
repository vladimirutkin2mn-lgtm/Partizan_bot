# Telegram production diagnostics — PR #625

Инструмент читает сохранённые данные production. Для FemDom доступен
[разбор среза от 02.12.2026 на релизе #655](TELEGRAM_PENDING_DRAFT_SCOPE.md#femdom-2026-12-02).

## Состав отчёта

Вход — UUID любого активного клиентского проекта. `product_id` читается из проекта,
а не задаётся вручную и не зашит для FemDom. Первый предполагаемый запуск — FemDom;
тот же инструмент подходит для Bizarre и CryptoJobsList.

| Область | Сохранённые доказательства |
|---|---|
| Продукт | Карточка с ценностью, USP, гипотезами/неопределённостями, ревизии |
| ЦА | Все сохранённые ICP с описанием, болью, триггером, оценками и revision |
| Сообщества | Полный реестр продукта, включая отсеянные; native snapshot, последний сохранённый контекст, fit/reason/evidence, семантический кеш |
| Поиск | Все сохранённые этапы всех доступных run_id, запросы/число кандидатов/ошибки/причины пропуска; latest pointer, refresh/retry, native/catalog/paid claims, лимиты и отрицательная память |
| Возможности | Все строки live, включая EXPIRED/неактивные; текущая map и архивные opportunity, связанные через ICP/experiment/action |
| Планы Telegram | Для каждого сохранённого плана выбранного продукта — opportunity ID, тактика, действие, статус, причины блокировки и признак выбора аккаунта |
| Аккаунт для кампании | Для каждого Telegram-слота продукта, связанного с клиентским аккаунтом этого проекта, — статусы слота и аккаунта, сохранённые разрешённые виды площадок и действий |
| Worker | Два общих heartbeat: state, run_count, last_success, last_error_type, возраст/устаревание; сохранённые решения/запуски только выбранного продукта |
| Генерация | Превью, draft cache, точный сохранённый `content_text`, creative plan, голос и записанные версии промптов; связанные OpenAI usage из журналов |
| Публикация | Все принадлежащие продукту experiments/actions, связанные receipts и observations с историей; сохранённые блокировки, join attempts и результаты исполнения |
| Автоматизация | Предпочтения канала, publisher mode, авторизация/дневной cap/joins, состояние подключения, publish guard, общий research FloodWait, мандат и решения worker |
| Runtime | Release SHA, текущие writer/prompt/voice/example-настройки отдельно для API и двух workers; доступность источников и наличие настроенных credentials без их значений |
| Полнота | Количество записей по источникам, NO_SAVED_DATA, неполные runs, недостающие связанные actions; статус сбора и границы доступной истории |

Actions в реальной схеме **не содержат product_id**. Их принадлежность определяется
через `distribution_experiment`; observations/receipts часто содержат только
`action_id` и читаются по этим связям. Архивные opportunities тоже не содержат
product_id: их связывают по известным ICP и opportunity_id. Прямой фильтр по product_id
терял бы эти записи.

История experiments в существующей модели принадлежит продукту. Если два проекта
используют один product_id, продуктовые записи общие; явно чужой project_id всегда
исключается. Глобальные heartbeat и время research FloodWait помечены как общие,
а не как доказательство обработки именно этого проекта.

`distribution_play_generation[].telegram_plays` содержит последний сохранённый набор
планов Telegram. Общий `play_count` учитывает все платформы. Для связи с сообществом
используется `opportunity_id`. Разрешения аккаунта читаются из
`client_telegram_campaign_bindings` на момент сбора. По пустому списку привязок
нельзя определить, какие ограничения действовали во время прежнего поиска.

## Границы полноты

`COLLECTED` означает, что доступные источники успешно прочитаны. Это не «вся история
с начала проекта» и не разрешение публикации. `PARTIAL` означает недоступный worker,
его журналы/конфигурацию либо различающиеся writer-настройки. Нездоровый heartbeat
отдельно отражается в `workers` и `automation.blockers` даже при успешном сборе.

- Discovery stage ledger хранит до 64 запусков / 30 дней. Старые checkpoint удаляются;
  native/catalog/refresh snapshots перезаписываются. Экспортируются все оставшиеся
  записи, без искусственного ограничения одним последним запуском.
- Observations сохраняют до 50 событий на action, publish guard — ограниченное окно.
  Изолированные записи без проверяемой связи с проектом/продуктом не экспортируются.
- Данные о вызовах writer, не попавших в cache/preview/action, могут оставаться только
  в логах. Текущий writer не приписывается старым текстам без сохранённой версии.
- Логи читаются за последние 24 часа, максимум 20 000 строк на сервис. Ротация может
  уменьшить окно. В отчёт попадают только структурированные события с project_id /
  product_id и принадлежащие продукту решения внутри общих worker results.
  Чужие, неструктурированные и несвязанные сообщения исключаются; отсутствие событий
  не интерпретируется как отсутствие ошибок. Исходные строки логов не сохраняются.
- Live Telegram и валидность удалённой сессии/доступность площадки не проверяются.
  `automation.assessment=SAVED_GATES_ONLY`, `send_authorized=false` всегда. Это не
  замена действующим preflight, funding, mandate и approval-проверкам исполнения.

## Выполнение и защита

В GitHub Actions выбрать **Telegram production diagnostics**, ветку **main**, UUID
проекта. Нужны существующие production secrets: DEPLOY_HOST, DEPLOY_PATH,
DEPLOY_SSH_KEY, DEPLOY_SSH_KNOWN_HOSTS. Новые secrets или кредиты провайдерам не нужны.

Workflow проверяет private-видимость репозитория и актуальный main SHA. API должен
исполнять этот же релиз; workers проверяются отдельно. Неудачная проверка API
завершает сбор ошибкой. Недоступный worker помечается `PARTIAL`, не заменяется
выдуманным состоянием. Нет деплоя, перезапуска или изменения настроек.

Чтение БД выполняется одной транзакцией PostgreSQL
`REPEATABLE READ READ ONLY` с statement timeout 30 секунд. Адаптер предоставляет
только SELECT. Для коллекций tenant и известные связи фильтруются в SQL, затем
повторно проверяются в сборщике. Бизнес-сервисы, recovery, очистка FloodWait,
генерация, поиск и Telegram transport не вызываются.

Выход — `telegram-production-diagnostics.json` в Actions artifact на 3 дня.
Репозиторий должен оставаться private; публикация artifact в public-репозитории
блокируется. Артефакт содержит клиентские тексты и доступен читателям private repo;
это не зашифрованное хранилище. В лог Actions выводятся только status и counts.
Credentials, session, secret reference, access hash и tracking/referral token не
входят в проекцию. Неизвестные поля исключаются. Приватные Telegram invites,
URL query/fragment, credentials в URL и распознаваемые credential-строки очищаются.
Результат не предназначен для публикации в исходном коде или публичном отчёте.

Локальная проверка без внешних вызовов:

```bash
ruff check .
pytest tests/test_telegram_production_diagnostics.py
python tools/validate_telegram_benchmark.py
python tools/reproduce_pipeline_handoffs.py
```

CI дополнительно проверяет PostgreSQL READ ONLY реальной попыткой INSERT,
которая должна завершиться ошибкой read-only transaction. Локально этот тест
пропускается, если DATABASE_URL не задан. Остальные тесты используют синтетические
данные и фиктивный SSH reader; production отчёт они не подменяют.

## Локальная проверка этой доработки (24.11.2026)

- Общий `ruff check .`: успешно.
- Новый набор плюс worker health, discovery stages, benchmark и writer v18:
  **64 passed, 1 skipped**. Пропущен только PostgreSQL integration без DATABASE_URL;
  он должен выполниться в CI с PostgreSQL.
- YAML workflow, shell-секции через bash -n и совпадение двух копий схемы: успешно.
- `validate_telegram_benchmark.py`: 10 постов / 30 вариантов, integrity verified.
- Неизменённый `reproduce_pipeline_handoffs.py` останавливается на
  `PRODUCT_DEPENDENCY_STALE`: его старый сценарий ожидает чтение ICP после смены
  продукта, а существующий guard это уже запрещает. Это не результат новой
  диагностики и не ошибка production, которую она якобы исправила.

Полный CI и реальный production report учитываются отдельно от этих локальных
проверок. Новый диагностический workflow до мержа не запускался.
