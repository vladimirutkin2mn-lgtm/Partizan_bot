# Partizan_bot

**Partizan Bot** — autonomous AI Growth Operator for internet-native products.

**Project continuity:** [current decisions, v18.6, human benchmark and open pipeline issues](docs/context/README.md).
Start there when resuming work; runtime observations are dated separately from implementation plans.

The core promise is simple:

> Give the system a product, a business goal, a budget and a target CAC — Partizan Bot researches audiences, finds concrete distribution opportunities, generates growth experiments, helps execute them, measures outcomes and learns what to scale.

<!-- PARTIZAN_PIPELINE_START -->
## Схема работы Partizan: от цели до результата

**Срез проверенного production-релиза: `ab2aac6a` · 2 января 2027 года.**
В main `c53a29c` (#755) — единая read-only оценка общей квоты для подбора
и финальный пересчёт под блокировкой. Кандидат от `c53a29c` уточняет
freshness P4 fallback в пилоте и диагностику пропущенного сравнения.
Это изменения кода; результат на рабочем проекте проверяется отдельно.
Эта схема описывает текущее устройство продукта, а не инструкцию включить все
доступные функции. [Деплой и smoke-проверка](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/actions/runs/53289088940)
подтвердили релиз. Это не доказывает результативность каждого канала или
активность каждого флага в каждом проекте. [Предыдущий срез схемы и накопленные исторические пояснения](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/docs/context/PIPELINE.md) сохранены в Git.

**Как читать схему:** сплошная линия — реализованный путь данных/управления
при выполнении указанных условий, пунктир — наблюдение, предложение или
отдельный, не подключённый автоматически контур. Условия активации и статусы
показаны в самих блоках и в таблице ниже. Владелец проекта определяет цель,
допустимые каналы, лимит расходов и полномочия; найденная площадка, прогноз,
черновик и даже технический доступ не дают новых полномочий сами по себе.

### Общая цепочка

```mermaid
flowchart TD
    INPUT["Ссылка / описание продукта, цель, бюджет и допустимый CAC"] --> CARD["Карточка продукта, уточнения и подтверждение"]
    CARD --> ICP["Гипотезы ЦА, приоритет и версия"]
    INPUT --> PLAN["Прогноз привлечения P1/P2, версия плана"]
    ICP --> PLAN
    CARD --> CONTEXT["Контекст продукта и автора; фактически подключённые версии"]
    PLAN -. "Прогноз не даёт полномочий" .-> PERM{"Что выбрано и разрешено владельцем? Мандат в пределах effective_from / effective_until, если заданы"}
    ICP --> PERM
    PERM -- "Telegram" --> CLOCK["Автоворкер: пауза 5 мин после итерации по умолчанию; отдельные часы поиска и отправки"]
    CLOCK --> TG["Сохранённые цели; новый поиск при потребности и наступлении срока"]
    TG --> VERIFY["Реестр → аудитория, язык, поверхность, доступ"]
    VERIFY --> TARGET{"Есть свежая допустимая цель и автор? Пилот: native <30 мин и sender < min(expiry, 15 мин от проверки)"}
    TARGET -- "Нет / неясно" --> WAIT["Сохранить запас / ждать next_attempt_at, retry_at или новых данных; показать причину, не считать пропуск нулём"]
    WAIT -. "Не ранее срока; проверить действующие права" .-> PERM
    TARGET -- "Да" --> DRAFT{"Нужен текст и есть место в общей квоте проекта за скользящие 24 ч? Подбор автора: та же оценка; writer: финальная блокировка"}
    DRAFT -- "Да" --> WRITER["v18.6: один текст, проверки и сохранение"]
    CONTEXT --> WRITER
    DRAFT -- "Можно использовать сохранённый" --> REVIEW
    DRAFT -- "Нет / неясно" --> WAIT
    WRITER --> REVIEW{"Ручное подтверждение или отдельный допуск?"}
    PERM -- "Meta" --> META["Внутренний предпросмотр объявления"]
    META --> REVIEW
    PERM -- "Исследование Reddit / TikTok и прочее" --> RESEARCH["Исследование / версия возможности ≠ право исполнения"]
    RESEARCH --> WAIT
    REVIEW -- "Нет" --> WAIT
    REVIEW -- "Да" --> GATE{"Свежая проверка действия, прав, интервалов, лимитов, бюджета и провайдера"}
    GATE -- "Нет / неясно" --> WAIT
    GATE -- "Да" --> ACTION["Разрешённое внешнее действие"]
    ACTION --> RECEIPT{"Квитанция / фактический статус, в том числе после таймаута"}
    RECEIPT -- "Отказ" --> WAIT
    RECEIPT -- "Неизвестно" --> RECON["Сверка без слепого повтора"]
    RECEIPT -- "Подтверждено" --> WORK["Учёт выполненной работы"]
    WORK --> RESULTS["Измеримые события и затраты; неизвестное не равно нулю"]
    RESULTS -. "При достаточных данных и политике" .-> LEARN["Гипотеза / research-only challenger / выводы"]
    LEARN -. "Отдельная проверка и решение о применении" .-> PLAN
```

На практике это несколько независимых штатных циклов, а не один непрерывный
синхронный запрос. Сохранение прогноза не запускает размещение; фоновые
источники сохраняют кандидатов независимо от writer, подтверждённая работа
и бизнес-результат измеряются отдельно. Подробные схемы уточняют условия
каждой стрелки. [Порядок автономного воркера](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/autonomous_growth_worker.py#L87-L119).

### Временные правила: что именно запускает следующий переход

На диаграммах и в таблице интервалы обозначают условия **реального кода** на `ab2aac6a`, если не отмечено иное. `default` — значение конфигурации по умолчанию, не подтверждение настройки каждого рабочего проекта. Часы UTC, кроме явно указанного отображения в UI. Скользящее окно 24 ч, календарный день UTC, TTL от первичного события, пауза после попытки, технический deadline запроса и отложенная квитанция — разные механизмы. Срок считается от указанного события, а не от последнего чтения таблицы/страницы. Если данных/прав не хватает, планировщик не заменяет неизвестность нулём или разрешением.

| Участок | Время и начало отсчёта | После срока / ошибки | Код |
|---|---|---|---|
| Общий воркер | После завершения итерации: default 300 с (min 60 с); conflict sweep: 5 с. Paid control: default 60 с (min 15 с). Обе паузы настраиваются. | На следующей итерации заново проверяем сроки проекта и права; это не период нового поиска. Advisory lock зависит от DB-сессии, не от истечения фиксированного TTL. | [docker-compose.prod.yml](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/docker-compose.prod.yml#L84-L111) · [autonomous_growth_worker.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/autonomous_growth_worker.py#L65-L139) · [paid_control_worker.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/paid_control_worker.py#L25-L61) · [database_advisory_lock.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/database_advisory_lock.py#L29-L56) |
| Здоровье воркера | max(60 с, 2 × interval + 30 с) от последнего heartbeat (обычно 630 с для autonomous и 150 с для paid). | Просрочен/нет успешного sweep/сбой → нездоровье, не дополнительное разрешение на внешнее действие. | [worker_health.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/worker_health.py#L54-L140) |
| Штатный discovery проекта | Обычный next_attempt_at = completed_at + 6 ч (настраиваемый interval, min 15 мин); ошибка от failed_at: 15, 30, 60, 120, 240, 360 мин; далее 360 мин. | Сохранить предыдущие пригодные планы; при допустимом source_retry_at учитывается более ранний/поздний срок с ограничениями (min 15 мин от now; при активном web позднее обычной периодичности не откладываем). Не подменять таймаут отказом. | [autonomous_opportunity_refresh.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/autonomous_opportunity_refresh.py#L522-L593) · [autonomous_opportunity_refresh.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/autonomous_opportunity_refresh.py#L1591-L1668) |
| Ручной штатный проход | Заявка живёт 30 мин; после завершения cooldown 15 мин либо более поздний next retry источника. | В ближайшем разрешённом проходе claim; просроченная заявка не исполняется, штатный worker не расходует поиск до срока без действующей заявки. | [telegram_search_requests.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_search_requests.py) |
| Онбординг / карточка / preview | Preview stage: <15 мин от updated_at (допуск будущего −30 с); cache общего поиска <24 ч от checked_at, одна ревизия. Отдельный starting move повтор той же фразы не ранее 24 ч. Сетевое чтение сайта connect 5 с / read 8 с на сокет. | Просроченный stage освобождает слот, не отменяет автоматически запрос провайдера; ошибка preview отображается, не выдумывает находку. До 3 редиректов, последующая попытка в разрешённом потоке. | [preview_progress.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/preview_progress.py#L10-L66) · [broad_research.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/broad_research.py#L253-L421) · [customer_starting_move.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/customer_starting_move.py#L82-L126) · [website_intake.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/website_intake.py#L132-L267) |
| Мандат и расходы | effective_from / effective_until при наличии; дневной денежный лимит — календарный день UTC. | До начала и с наступлением конца не исполнять. Истечение дня не снимает неизвестные внешние обязательства. | [autonomy_service.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/autonomy_service.py#L135-L148) · [autonomy_service.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/autonomy_service.py#L252-L269) |
| Telegram: native / linked / резервы | Native 24 ч или 6 ч при подтверждённом дефиците в общем окне 4/24 ч; история фраз 7 дн. Linked доп. сохранённые посты 14 дн. Similar и hub отдельный слот каждой операции 24 ч, перенос ≥6 ч; TTL similar 7 дн, hub 30 дн; hub history ≤90 дн, источник 7 дн. | Ждать допустимого срока и de-dup; просроченные/неактуальные записи не передавать; FloodWait/неизвестный результат не no-fit. См. диаграмму поиска и таблицу источников ниже. | [community_first_telegram_adapter.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/community_first_telegram_adapter.py#L1124-L1465) · [telegram_linked_community_leads.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_linked_community_leads.py#L15-L17) · [telegram_hub_reserve.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_hub_reserve.py) · [telegram_research.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_research.py#L27-L30) |
| Telegram: внешний поиск | TGStat ≤1/24 ч. SearXNG global 45 мин, 4/3 ч и 32/24 ч, product 90 мин и 16/24 ч, engine 16/24 ч; scan <6 ч, перенос ≥6 ч от успешного переноса, pending 24 ч. HTTP 8 с; паузы сервис/движок см. ниже. | Если нет слота / следующий срок позже / снимок старый → не обращаться или ждать; неопределённая попытка не освобождает сетевой слот и не допускает оплачиваемый fallback. | [telegram_searxng.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_searxng.py) · [telegram_searxng_limits.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_searxng_limits.py) · [telegram_searxng_client.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_searxng_client.py) · [telegram_searxng_reserve.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_searxng_reserve.py) |
| Сроки доступности Telegram | Снимок community first Opportunity от checked_at: 7 дн; обычная post opportunity: published_at + 7 дн; native пост канала ≤14 дн от даты поста; группа активность ≤14 дн, размер и сохранённый язык ≤24 ч; saved-target snapshot ≤30 мин. | Expired / stale / RECHECK_REQUIRED → не считать актуальным и проверить в следующем допустимом проходе. Повторный read не продлевает возраст исходного поста. Решение об аудитории не обязано пересчитываться по тому же таймеру. | [customer_live_opportunities.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/customer_live_opportunities.py#L204-L230) · [community_first_live_opportunities.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/community_first_live_opportunities.py#L38-L105) · [telegram_participation_target.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_participation_target.py#L97-L114) · [telegram_group_suitability.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_group_suitability.py#L142-L171) · [telegram_saved_target_bridge.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_saved_target_bridge.py#L73-L123) |
| Пул (пилот) | Snapshot цели <30 мин от source_checked_at; sender evidence до min(expiry, checked_at +15 мин), в том числе P4 fallback; sender call ≤20 с, disconnect 3 с; sweep budget 65 с, lease 2 мин; binding — min всех дедлайнов, не более 24 ч. | Истёкший sender access → неизвестен, допустимый штатный probe; истёкший native → новая допустимая проверка источника. Протухшая привязка не допускает новый текст/исполнение; неизвестный исход и revocation разрешаются по состоянию, не по истечению lease. P3–P8 отдельно: identity check <24 ч. | [workspace_pool_targets.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/workspace_pool_targets.py#L216-L251) · [workspace_pool_targets.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/workspace_pool_targets.py#L629-L689) · [workspace_pool_allocation.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/workspace_pool_allocation.py#L357-L437) · [project_profile_assignments.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/project_profile_assignments.py#L237-L244) |
| Автор и writer | Кэш v18.6 по ключу точного входа, не TTL. У обычной composer-ветки нет отдельного фиксированного бизнес-таймаута; pool отключает SDK retries. Истории: ≥72 ч от предыдущей публикации аккаунта. | Неоднозначный ответ может быть тарифицирован; до сверки не повторять. Явный ответ о допуске 401/403/429 — отдельное решение. Истечение интервала историй не заменяет согласие. | [action_drafting.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/action_drafting.py#L737-L845) · [voice_draft_cache.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/voice_draft_cache.py#L85-L113) · [telegram_story_limits.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_story_limits.py#L14-L33) |
| Вступление и черновик | Доказательство native ≤24 ч, join 3 попытки/календарный день UTC; reply target <24 ч, сохранённый reply истекает при prepared_age ≥24 ч или известной целевой published_age ≥24 ч. Общая квота подготовки — rolling 24 ч. | При просроченности recheck/отбор новой цели, без writer вне квоты; просроченный reply не занимает пригодную квоту; неизвестный факт отправки не разрешает повтор той же цели. | [telegram_autonomous_membership_recovery.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_autonomous_membership_recovery.py#L212-L370) · [telegram_group_format.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_group_format.py#L107-L114) · [telegram_draft_capacity.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_draft_capacity.py#L153-L237) |
| Telegram: фактическая отправка | Проект client-owned: min 1 мин, 10/rolling24 ч, дубль текста на цель 24 ч; настроенный дневной предел auto 1–10 (default 1); аккаунт 90 мин, тот же канал 24 ч и ≥2 промежуточных поста. | Учитывать предыдущие попытки; не отправлять при cadence/permission block, вернуться после допустимого срока и повторной проверки. Неопределённый исход не превращается в разрешение на повтор. | [telegram_client_governance.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_client_governance.py#L370-L443) · [telegram_client_publishing_impl.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_client_publishing_impl.py#L1775-L1808) · [telegram_client_publishing_impl.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_client_publishing_impl.py#L1907-L1929) |
| Meta (managed и подключение) | OAuth/guided state 15 мин от выдачи; отдельная client-owned activation authorization TTL 15 мин default от выдачи; API timeout 20 с на запрос. Treasury verification ≤24 ч; test_days default 5 (1–30) от создания резерва. Final report ≥48 ч после подтверждённой PAUSED и spend snapshot ≤15 мин. | Просроченный state отклоняется, срок/treasury → pause/reconciliation; неопределённый результат сохраняет резерв; release только отдельной операцией с финальным доказательством. | [customer_meta_oauth.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/customer_meta_oauth.py#L253-L311) · [customer_meta_guided_setup.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/customer_meta_guided_setup.py#L160-L204) · [meta_marketing_api.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/meta_marketing_api.py#L123-L124) · [meta_budget.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/meta_budget.py#L292-L342) · [meta_budget.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/meta_budget.py#L480-L509) · [meta_paid_control.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/meta_paid_control.py#L233-L251) |
| Измерение и AutoResearch | Telegram challenge 15 мин; website analytics state 10 мин, refresh если срок ≤60 с, claim 45 с, HTTP 12 с; отчёт 30 календарных дней UTC, интерфейс 7/30. Evidence trial max 168 ч default, >0 и ≤2160 ч; P9b attribution 1–90 дн configurable. | Просроченное подтверждение не подключает измерение, временная ошибка — неопределённость; слишком длинное сопоставление trial → FAILED evaluator, не автоматическое истечение READY challenger. P9b — созревание окна, не автоматическое исполнение. | [results_telegram_membership.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/results_telegram_membership.py#L142-L219) · [results_website_analytics.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/results_website_analytics.py#L103-L260) · [results_website_analytics.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/results_website_analytics.py#L428-L468) · [growth_autoresearch_schemas.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/growth_autoresearch_schemas.py#L49-L63) · [growth_autoresearch_evaluator.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/growth_autoresearch_evaluator.py#L419-L430) · [project_growth_result_source.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/project_growth_result_source.py#L422-L480) |

**Контрольные примеры:** (1) воркер проснулся спустя 5 мин, а `next_attempt_at` ещё в будущем — повторный обычный поиск не запускается, но допустимая подготовка по рабочему плану может продолжаться; (2) новый снимок не делает старый пост моложе, ответ в старую группу нельзя сгенерировать лишь потому, что сообщество сегодня проверили; (3) после часового/дневного окна не переотправлять действие с неизвестным исходом — сначала подтвердить прежнюю попытку. Смена даты и новый технический слот сами по себе не дают права на расходы или отправку.

### Статус связей

| Участок | Реализовано на текущем SHA | Граница подтверждения / что не следует из выпуска |
|---|---|---|
| Карточка продукта и ЦА | Ревизии, уточнения, инвалидация зависимых данных, рейтинг гипотез; P1/P2 прогноз и сохранение версии | Гипотеза ЦА ≠ подтверждённый спрос; сохранение плана не передаёт права исполнения |
| Telegram: поиск и оценка | Нативные источники, локальные ссылки, рекомендации, каталог, общий веб-резерв и посты-подборки (#753) | Сбор адреса ≠ пригодность; живой эффект подборок и себестоимость оценки ещё не измерены; Tavily пока разовый утверждённый импорт, не плановый API |
| Telegram: подготовка | Действующая v18.6; общая квота до writer (#752), проверка контекста и допуска | Фактическая экономия и последующая пригодность не доказаны smoke-тестом |
| Пул и планирование | P1–P8 смёржены; отдельный ограниченный пилот сравнения авторов | P3–P8 не универсальный подключённый контур исполнения, synthetic ≠ production; нет автоматического предоставления прав |
| Характер, тон, профиль | Сохранение версий/подготовка профиля и writer существуют как отдельные механизмы | В проверенном deploy `persisted_voice_writer_enabled=false`; полная передача ICP/фактического профиля в writer остаётся целевой |
| Telegram: исполнение | Раздельные consent, policy, checks и квитанции; технические и денежные ограничения | Права и режим конкретного проекта проверяются отдельно; ручное подтверждение не означает успешную отправку |
| Meta / другие каналы | Внутренний Meta preview, проверка допуска; research layers Reddit/TikTok | Предпросмотр не равен внешней кампании; client-owned зависит от readiness и отдельного подтверждения; managed PAUSED-only, финальная активация не готова; автоматическая публикация не обещана для остальных каналов |
| Результаты / AutoResearch | Учёт действий, подключение событий, ограниченные исследовательские контуры | Нет данных ≠ ноль клиентов; предложение/новый champion не означает замену рабочего промпта, профиля или стратегии; P9a/b смёржены, P9c/d остаются открытыми PR; сквозной цикл не подтверждён |

### Подробные схемы

<details>
<summary>1. Продукт, аудитория, каналы и Meta</summary>

### Продукт, аудитория, цель и доступные каналы

```mermaid
flowchart TD
    SOURCE["Ссылка или описание продукта"] --> INTAKE["Прочитать источник: connect 5 с / read 8 с на сокет; разобрать продукт"]
    INTAKE --> CARD["Черновик карточки: факты и предположения"]
    CARD --> ASK{"Нужны уточнения?"}
    ASK -- "Да" --> ANSWER["Ответ владельца"] --> INTAKE
    ASK -- "Нет" --> CONFIRM["Владелец подтверждает карточку, цель и бюджет"]
    CONFIRM --> ICP["Актуальный для ревизии рейтинг гипотез ЦА"]
    ICP --> PREVIEW["Ограниченный первый поиск: слот этапа < 15 мин от updated_at; общий preview cache < 24 ч той же ревизии"]
    PREVIEW --> FOUND{"Есть подтверждённая источником возможность?"}
    FOUND -- "Да" --> SHOW["Показать возможность, не выдавать право исполнения"]
    FOUND -- "Нет или источник недоступен" --> RETRY["Показать причину; освободить слот при завершении/сбое; просроченный слот допускает новый запуск"]
    CONFIRM --> FULL["Полное исследование при наличии допуска"]
    ICP --> FULL
    SHOW --> SETUP["Выбор направления, режима и подключений"]
    RETRY --> SETUP
    FULL --> SETUP
    SETUP --> CHANNEL{"Режим конкретного канала"}
    CHANNEL -- "OFF" --> OFF["Не использовать канал"]
    CHANNEL -- "RESEARCH_ONLY" --> RESEARCH["Исследование и доступный предпросмотр"]
    CHANNEL -- "AUTO" --> READY{"Поддержан и пройдены допуски?"}
    READY -- "Нет" --> BLOCK["Не исполнять, показать блокер"]
    READY -- "Да" --> EXEC["Штатное исполнение с полномочиями"]
```

- Первичный анализ уточняет продукт **до предоставления права на работу**.
  Карточка отделяет подтверждённые факты от гипотез. Первый поиск после подтверждения ограничен: найденный публичный адрес сам по себе не доказывает
  соответствие аудитории, возможность публикации или приобретение клиента.
  При недоступности поиска не выдумывается находка; можно продолжить исследование
  без добавления средств на привлечение. Полное исследование также возвращает карту возможностей за пределами исполняемых каналов.
- ICP — набор ранжированных гипотез, а не измеренный спрос. Код ранжирует
  и группирует повторы; сохраняет ревизию и результат, переиспользует его при
  совпадающей карточке. Запасные шаблонные сегменты не равны результату LLM; для реального пересчёта изменённого продукта при недоступном провайдере замена аудитории тестовыми данными запрещена.
- Подтверждение новых фактов сохраняет ревизию и историю, инвалидирует прежние
  результаты и помечает характер как требующий пересмотра. Только изменение
  языков поиска не меняет ревизию. Для нового подтверждённого изменения
  при уже активном поиске Telegram восстановление сегментов возможно в
  разрешённом поиске; при совпадении сегментов допускается проверенное
  переиспользование решений об аудитории. Исторические правки, чтение карточки
  и сохранение настроек сами по себе не запускают платный пересчёт, новую
  генерацию характера, изменение профиля или публикацию.

Источники: [первичный поиск и подтверждение](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/customer_funnel.py#L280-L389),
[переиспользование и актуальность ICP](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/icp_service.py#L29-L134),
[правка карточки и история](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/customer_product_rescan.py#L464-L574),
[изменение только языков](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/customer_product_card.py#L201-L238),
[правило обновления продукта](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/docs/context/PRODUCT_REFRESH.md).

**Режим канала и режим издателя — разные настройки.** По умолчанию все четыре
канала в `RESEARCH_ONLY`, издатель `MANUAL`; включение исследования не есть
согласие на автоматическое исполнение.

| Канал | Реализованный контур и ограничение |
|---|---|
| Telegram | Исследование, подготовка и исполнение в действующем контуре; для AUTO — клиентский аккаунт, действующее подключение, разрешение автоматизации, готовность, баланс. Права конкретной площадки и подтверждение текста — отдельные проверки. |
| Instagram & Facebook (Meta) | Версионный внутренний рекламный черновик без брони бюджета и отправки в Meta. Возможность платной работы отделена; предусмотрен клиентский OAuth с допуском, режим аккаунта Партизана проходит отдельную операторскую настройку. |
| Reddit | Исследование; есть отдельный клиентский адаптер публикации при подтверждённом подключении и готовности. Общий AUTO-контур канала не поддержан. |
| TikTok | Исследование и отдельные предусмотренные адаптеры; общий AUTO-контур канала не поддержан. Нельзя выдавать исследовательскую карту за исполненные действия. |

[Режимы каналов и выбор](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/customer_channels.py#L47-L73),
[проверка клиентской настройки AUTO](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/customer_channels.py#L282-L319),
[проверка готовности](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/customer_channels.py#L677-L746).

#### Как Partizan готовит объявление для Meta

```mermaid
flowchart TD
    BRIEF["Актуальный рекламный бриф и данные продукта"] --> PREVIEW["Внутренний версионный предпросмотр"]
    PREVIEW --> REVIEW["Просмотр и отзыв к этой версии"]
    REVIEW --> OPT{"Отдельно разрешён платный сценарий и выбраны размещения?"}
    OPT -- "Нет" --> WAIT["Сохранить предпросмотр, без кампании и списания"]
    OPT -- "Да" --> MODE{"Клиентский аккаунт или managed?"}
    MODE -- "Client-owned" --> OAUTH["Подключение: OAuth state 15 мин от выдачи; истёк → начать заново"]
    OAUTH --> CLIENT{"Права, спецификация, бюджет и готовность провайдера?"}
    CLIENT -- "Нет / неясно" --> WAIT
    CLIENT -- "Да" --> CSTAGE["Создать PAUSED с client-owned daily budget; API HTTP timeout 20 с"]
    CSTAGE --> CSTAGED{"STAGED подтверждён, точные IDs?"}
    CSTAGED -- "Нет / неясно" --> CUNKNOWN["Сверить состояние, не активировать"]
    CSTAGED -- "Да" --> CAUTH["Отдельная exact budget activation authorization; TTL 15 мин default"]
    CAUTH --> CGATE{"Действует consent, authorization не истекла/не attempted/не consumed; Growth Balance готов?"}
    CGATE -- "Нет / неясно" --> CUNKNOWN
    CGATE -- "Да" --> ACTION["Записать attempted; затем активировать ad → ad set → campaign"]
    ACTION --> RECEIPT["Квитанции и учёт реальных событий; неизвестное → сверка"]
    MODE -- "Managed" --> READY{"Операторский допуск, размещения, капитал, бюджет и свежая treasury verification ≤ 24 ч?"}
    READY -- "Нет / неясно" --> WAIT
    READY -- "Да" --> RESERVE["Резерв media cap + комиссия ДО первого внешнего запроса; end_time = reserve_created_at + test_days (5 дн default, 1–30)"]
    RESERVE --> CREATE["Записать CREATING и создать PAUSED-кампанию; API HTTP timeout 20 с на запрос"]
    CREATE --> KNOWN{"Есть подтверждённый исход?"}
    KNOWN -- "Ошибка / неизвестно" --> RECON["CREATION_RECONCILIATION_REQUIRED; сверка без повтора, удерживать резерв"]
    KNOWN -- "PAUSED подтверждён" --> CONTROL["Paid control после итерации 60 с default; managed launch preflight ещё не реализован"]
    RECON -- "Кампания подтверждена" --> CONTROL
    CONTROL -- "ACTIVE / срок end_time / treasury expiry / cap / discrepancy" --> PAUSE["Запрос PAUSE при необходимости, подтвердить статус; удерживать резерв"]
    CONTROL -- "PAUSED" --> FINAL
    PAUSE --> FINAL{"≥48 ч после подтверждённой паузы; spend report ≤15 мин; суммы совпадают и есть финальное операторское доказательство?"}
    FINAL -- "Нет / неясно" --> CONTROL
    FINAL -- "Да" --> RELEASE["Оператор может завершить резерв; не автоматический release"]
```

RESEARCH_ONLY готовит внутренний черновик, а не кампанию.
Вход: актуальное название и описание, допустимый сохранённый сегмент или
факты о ЦА, реальная ссылка, существующее подходящее изображение либо
локально созданный PNG. Версия привязана к входам; при смене фактов старая
версия не выдаётся за актуальную. Отзыв сохраняется к точной версии, не
является автоматическим запуском перегенерации или рекламы. Выбор размещения
Facebook/Instagram/BOTH отделён от запуска. Платный путь отдельно проверяет
аккаунт, права, размещения, платёжную готовность и лимит. В managed-сценарии
до первого внешнего запроса создания резервируются полный media cap и комиссия,
записывается CREATING; неизвестный исход удерживает резерв до сверки.
Управляемый Meta-режим в общей клиентской проверке `execution_ready=false`. Финальный managed launch preflight ещё не реализован в этой версии: неожиданный ACTIVE приводит к pause/reconciliation, не к подтверждению запуска. Подготовка PAUSED не доказывает активацию. После подтверждённой паузы 48 ч и успешного spend-report не старше 15 мин оператор сверяет последнюю и учтённую суммы с ожидаемой и сохраняет final evidence_ref; истечение времени само по себе не release. [Черновик](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/meta_ad_preview.py#L214-L313),
[отзыв](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/customer_channel_routes.py#L650-L662),
[правила Meta](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/docs/META_ADS_MVP.md),
[client-owned и managed PAUSED staging](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/execution_adapters.py#L423-L434) · [резерв только managed](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/execution_adapters.py#L479-L515) · [отдельная activation authorization, проверки TTL и активация](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/paid_activation.py#L72-L199) · [резерв и начало создания](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/meta_budget.py#L230-L343),
[неизвестный исход и удержание резерва](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/docs/META_BUDGET_CONTROLS.md).

</details>

### Схема работы Partizan: Telegram

<details>
<summary>Telegram: единый реестр, квалификация, пополнение и поиск по потребности</summary>

**Штатный контур.** Сначала используем уже собранные данные. Поиск адресов,
оценка аудитории, наличие подходящей цели, подтверждение права писать и создание
черновика — разные события. Ни обнаруженная ссылка, ни запись в резерве не дают
права публиковать.

```mermaid
flowchart TD
    A["Активный проект: карточка, ЦА, языки, разрешённые форматы"] --> TIMER{"Наступил next_attempt_at? Обычно 6 ч после завершения; или действующий ручной запрос (30 мин)"}
    TIMER -- "Нет" --> WAITCLOCK["Не запускать поиск; обычная подготовка использует последний рабочий план"]
    TIMER -- "Да" --> B["Штатный проход: локальные ссылки и ранее найденные адреса; доп. посты до 14 дней"]
    B -. "Сбой общего прохода" .-> BACKOFF["Сохранить план; повтор через 15/30/60/120/240/360 мин по числу ошибок"]
    BACKOFF --> WAITCLOCK
    B --> REG["Общий реестр Telegram: новые адреса непроверенные"]
    REG --> QUAL["Проверка реестра: Telegram ID, тип, доступ, аудитория; группа активна ≤ 14 дн, размер / перенесённый язык ≤ 24 ч"]
    QUAL --> SEM{"Новая аудитория / изменилось свидетельство? Settled verdict не пересчитываем по TTL"}
    SEM -- "Нужна оценка и есть допуск" --> SEMLLM["Cache 60 дн, evidence recheck 24 ч, claim 2 мин; OpenAI timeout 20 с без SDK retry"]
    SEMLLM -- "Подтверждён результат" --> PRE
    SEMLLM -- "Retryable ошибка" --> SEMWAIT["Не решение об аудитории; повтор через 15 мин → 6 ч по backoff"]
    SEM -- "Уже принято решение" --> PRE["Оценка запаса проверенных целей; языковое покрытие со снимка < 30 мин"]
    SEM -- "Нужна оценка, но нет допуска" --> SEMHOLD["Оставить UNKNOWN; не увеличить пригодный запас"]
    SEMHOLD --> PRE
    SEMWAIT --> PRE
    PRE --> TARGET["Готовые цели для плана; пост канала ≤ 14 дн, reply < 24 ч; saved-target check ≤ 30 мин; причины блокировок"]
    PRE --> N["Native: контекст, потребность, очередь; до 4 попыток / скользящие 24 ч"]
    N --> R["Приоритет переноса hub/similar: до 3; пауза 6 ч; pending последние 24 ч (max 6); TTL hub 30 дн / similar 7 дн"]
    R --> D{"Native-слот наступил? 6 ч только при дефиците, same scope, completed и обычном проходе; иначе 24 ч; FloodWait/лимиты"}
    D -- "Да" --> SRC["Один источник: фраза (память 7 дн) / похожие (24 ч) / hub (24 ч; история до 90 дн; тот же источник 7 дн)"]
    SRC -- "Завершён ответ" --> FOUND["Новые кандидаты: фильтры и сохранение; остаток — в резерв"]
    SRC -- "Ошибка / FloodWait" --> NERR["Сохранить ошибку и паузу: не no-fit; бесплатный каталог проверяет свои условия"]
    NERR --> CATG
    FOUND --> REG
    D -- "Нет или неизвестно" --> CATG
    FOUND --> CATG{"Нет новых linked, переноса similar/hub или нового hub-резерва; остаётся потребность?"}
    R -- "Перенос из резерва" --> CATG
    CATG -- "Да, при допуске и в пределах слота каталога" --> CAT["TGStat: до 1 / 24 ч от попытки или Retry-After; HTTP timeout 8 с"]
    CAT --> REG
    CATG -- "Нет" --> SNAP
    CAT --> SNAP["Только чтение состояния веб-резерва и итогов SearXNG"]
    SNAP --> P{"Подтверждён no-fit нужного native-формата; исчерпаны свободные источники; разрешены расходы?"}
    P -- "Да, не adaptive и не A/B" --> OA["OpenAI web: до 1 / календарный день UTC на продукт; месячный бюджет"]
    OA --> REG
    P -- "Нет или неизвестно" --> WAIT["Сохранить исход, ждать допустимого next_attempt_at / retry источника; не no-fit"]
    TARGET --> G{"Менее 5 доступных целей или отсутствует разрешённый формат?"}
    G -- "Да, остались подсказки и раунды" --> MORE["Дополнительный бесплатный раунд (до 3 раундов в том же проходе)"]
    MORE --> B
    G -- "Нет или исчерпан лимит" --> NEXT["Результат прохода; next_attempt_at = end + 6 ч default или подтверждённый retry ≥15 мин; отдельно допуск к подготовке"]
    NEXT -. "При штатном фоновом поиске и одном раунде" .-> PER["Периодический prospecting в том же проходе; общего native cooldown 24 ч не обходит"]
    A -. "Отдельно разрешённый эксперимент" .-> AB["Shadow 7 суток; реальный A/B: окна 6–24 ч, 1–31 пара; версия и окно обязательны"]
    AB --> ABGATE{"Текущая версия и окно? Для B остаток ≥15 мин проверки / ≥30 мин сбора+проверки"}
    ABGATE -- "Да" --> ABRUN["Отдельный эксперимент в своём окне; общие лимиты и права"]
    ABGATE -- "Нет" --> ABSTOP["Не выполнять эксперимент; сохранить неизвестность"]
```

У схемы нет единого линейного «обхода всех источников»: часть операций может
быть пропущена, отдельные источники имеют собственные окна, а сбор SearXNG
проходит асинхронно. Перед первым раундом оценивается покрытие реестра
и доступных форматов; после предвалидации используем проверенные цели.
При дефиците разрешённых форматов учитываются конкретные канал/группа и язык.
Дополнительные раунды объединяются с сохранёнными результатами; их итог
не даёт разрешения вступать, готовить или отправлять сообщения.

**Пять разных решений о достаточности.** Это не взаимозаменяемые лимиты.

| Что измеряем | Условие и последствия |
|---|---|
| Адаптивный план поиска | Цель — 5 пригодных для подготовки целей, включая прежние; максимум 3 раунда, с выходом при отсутствии новых гипотез. Это не квота публикаций и не требование 5 новых сообществ. |
| Покрытие native | Не менее 3 подтверждённых сообществ; при выбранных языках дополнительно оценивается минимум 3 на каждый из них. Достаточность проверяется совместно с дефицитом форматов. Неизвестное покрытие не считается нулём. |
| Покрытие форматов | Хотя бы одна свободная цель каждого разрешённого формата (комментарий канала / сообщение или ответ в группе). Недостающий формат обосновывает приоритет поиска независимо от общей численности целей. |
| Дневной запас для web | Готовые тексты + допустимые свободные цели, без удвоения адреса и заблокированных/неподтверждённых записей. Владелец задаёт дневной лимит; при его отсутствии планирование использует 1. Сбор допускается по дефициту формата даже при полном дневном запасе; перенос ограничен min(3, дневной лимит − запас) с вычетом ожидающих проверок. При неполном снимке переноса нет. |
| Подготовка и отправка | Фактическая квота/резерв проекта проверяется отдельно до writer; пригодная цель и свободное место в поисковом резерве не означают свободный слот черновика. Правила подготовки и свежей отправки — в разделе «Подготовка, вступление и публикация». |

[Адаптивный отбор](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/autonomous_opportunity_refresh.py#L404-L514) ·
[Порог покрытия native](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/community_first_telegram_adapter.py#L1124-L1182) ·
[Покрытие форматов](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_search_surfaces.py) ·
[Дневной запас и перенос](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_searxng_demand.py) ·
[Предел подготовки проекта](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_draft_capacity.py).

**Источники и резервы в текущем коде.** Подключение источника и возможность
следующей попытки проверяются отдельно; лимиты — верхние границы, не
обязательное число обращений. Все кандидаты проходят общий реестр и его
обычные правила отбора. Для переноса из резервов сверяем контекст продукта,
языки/источник, известные идентификаторы и имена, ограничения отправителя
и состояние очереди; дубликаты не увеличивают результат.

| Источник / режим | Работа и лимиты |
|---|---|
| Сохранённые ссылки / linked | Локальный разбор описания, сохранённых постов, кнопок, гиперссылок, публичных репостов и связанных каналов подтверждённых сообществ; до 3 новых публичных адресов за проход без дополнительного сетевого чтения. Для дополнительных сохранённых постов канала — окно 14 дней. |
| Telegram: фраза / связанная тема | Обычная ротация сегментов, языка и нужного формата. Общий native-лимит для фраз, рекомендаций и hub — до 4 попыток за скользящие сутки, минимум 6 часов при подтверждённом дефиците и завершённой предыдущей попытке, иначе 24 часа; историю запросов помним 7 дней. Сбой и FloodWait не считаются no-fit. |
| Telegram: похожие каналы | В native-слоте вместо фразы при нехватке канала и пригодном публичном источнике. Первые до 3 кандидатов и отдельный резерв до 21 оставшегося на 7 дней. Следующая передача до 3 при дефиците и по истечении 6 часов, учитывает максимум 6 ожидающих рекомендаций за последние сутки. |
| Telegram: посты-подборки (hub) | В том же native-слоте, не более одного чтения истории за 24 часа. Только обычный поиск при измеренном дефиците формата; после TOPIC/RELATED_TOPIC; нет новых linked-адресов, актуального веб-резерва, пригодного резерва hub, свежих native pending и назначенного/ожидающего окна A/B; при нехватке канала учитываем приоритет резерва similar. Проверенный публичный источник: до 50 последних сообщений, только не старше 90 дней, не менее 3 публичных имён в посте; тот же источник не повторяем 7 дней после состоявшейся попытки. До 120 кандидатов в резерве продукта на 30 дней; перенос до 3 сразу или позднее с интервалом 6 часов, учитывая свежую очередь UNKNOWN/NOT_CHECKED (верхняя граница 6 на момент проверки). Это ограничитель дополнительного притока, не глобальная атомарная квота всех источников. Извлечение, фильтрация и перенос без LLM. Не входит в изолированный ручной source-check или periodic prospecting. |
| TGStat | Независимая бесплатная попытка каталога при необходимости и совпавшей категории, до одной в 24 часа и до 12 новых записей; ошибка доступа, ограничение частоты и неизвестный ответ отдельно. Не запускается ради исчерпания слотов. |
| SearXNG | Отдельный общий воркер; запрос одной страницы к одному доступному движку. В установке до 4 за 3 часа и 32 за 24 часа, минимум 45 минут между запросами; для продукта минимум 90 минут и до 16 за сутки, для движка до 16 за сутки. Паузы провайдера обязательны. Общий веб-резерв 50 адресов; до 3 адресов за один допустимый проход не чаще 6 часов при дневной нехватке и с учётом pending. Сбор и резерв без LLM. |
| Tavily | Не самостоятельный плановый поиск: разовую согласованную партию из внешнего исследования можно после предварительной сверки и подтверждения импортировать в тот же веб-резерв 50. Атомарная запись и квитанция, защита от дублей, метка источника, без новой сетевой попытки и без изменения счётчиков SearXNG. Передаёт обычный воркер. Прямые API Serper/Tavily и Crawlee — изолированные пилоты, не включённая альтернатива текущему поиску. |
| OpenAI web | Платный последний fallback только при явном допуске и настроенном бюджетном резервировании; до одного Telegram-запроса за день UTC на продукт, месячный лимит по резерву оценённой цены. При наличии реестра требуется подтверждённый дефицит, состоявшийся no-fit штатной native-фразы нужных формата и языка в этом проходе, допустимые пустые результаты каталога и SearXNG, отсутствие новых свободных кандидатов. Ошибки/паузы/неполное исполнение не открывают расходы. Нет платного fallback в adaptive, periodic или A/B. |

Подробности по [linked](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_linked_community_leads.py),
[similar и hub](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/docs/context/TELEGRAM_LINKED_COMMUNITIES.md),
[TGStat](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_tgstat_catalog.py#L264-L359),
[SearXNG](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/docs/SEARXNG.md#очередь-и-лимиты),
[Tavily: импорт партии](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/docs/context/TELEGRAM_WEB_SOURCE_PILOT.md#передача-партии-в-общий-резерв),
[порядку свободных источников](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/community_first_audience_engine.py#L482-L551)
и [условиям платного fallback](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/community_first_audience_engine.py#L641-L705).

**Фоновая веб-очередь.** foreground-проход только читает состояние SearXNG
и его резерва; не расходует сетевой слот. Сбор и передача — независимые решения
одного воркера:

```mermaid
flowchart TD
    S["Свежий сохранённый итог проверки, актуальный проект и права"] --> W["Веб-воркер штатного цикла: оценить формат, дневной запас и очередь; снимок моложе 6 ч"]
    M["Разрешённая служебная заявка"] --> J["Выбор слота; durable ручной заявке приоритет в первом допустимом окне; только manual source-check ≥15 мин"]
    W --> C{"Нужен свободный формат / запас и есть ёмкость? Глобально 45 мин, 4 / 3 ч, 32 / 24 ч; проект 90 мин, 16 / 24 ч; движок 16 / 24 ч"}
    C -- "Да, доступен слот" --> J
    C -- "Нет или неизвестно" --> KEEP["Новый запрос не нужен или пока запрещён"]
    J --> GET["Одна страница SearXNG, HTTP timeout 8 с, фильтр публичных адресов"]
    GET -- "Успешный ответ" --> R["Общий веб-резерв до 50; инвалидация scope, явного возрастного TTL нет"]
    GET -- "HTTP429/401/403 или отказ движка" --> ERR["Паузы: сервис 24/48 ч; движок 24/48/6 ч; более долгий Retry-After"]
    GET -- "Таймаут / неизвестный исход" --> ERR2["Слот занят; не no-fit, не повторять вслепую"]
    ERR2 --> KEEP
    ERR --> KEEP
    PILOT["Согласованная разовая партия Tavily"] --> PROOF["Proof Tavily < 10 мин от preview; повторная сверка, атомарный импорт и квитанция"]
    PROOF --> R
    W --> V{"Дневной запас ниже лимита; есть кандидаты и свободная очередь? Учитывать pending последних 24 ч"}
    R --> V
    V -- "Да; первый перенос сразу или ≥6 ч от успешного переноса; новый свежий снимок" --> T["До 3 в единый реестр как RESEARCH_ONLY"]
    V -- "Нет или неизвестно" --> KEEP
    T --> Q["Обычный штатный проход квалификации"]
```

Права и лимиты проверяются повторно в момент исполнения. Ручной сбор адресов
не требует дефицита, но не выполняет перенос, paid-поиск или генерацию:
при занятости доступная заявка ждёт первое разрешённое окно с приоритетом
над плановым запросом. В режиме `ALL` ставится в ожидание только шаг SearXNG;
Google-режимы — отдельные служебные проверки, а не новые постоянно
подключённые поисковые движки. Для ручной native-проверки есть NATIVE и SIMILAR
в режиме prospect-only; hub-only нет. Запрос владельца на дополнительный
**обычный** проход — иной режим, с прежними правами и расписанием.
Фоновый periodic prospecting проверяет бесплатные источники без перепроверки
текущей карты/генерации и без hub или выгрузки native-резервов similar/hub.
Он не создаёт дополнительную квоту. При корректном и актуальном общем
веб-резерве обычный проход не открывает ни чтение hub-истории, ни перенос
из hub-резерва. Неактуальный резерв другой области не блокирует попытку.
Сохранение новых адресов в hub-резерв или их перенос подавляют каталог
и платный fallback в этом проходе.


**Дополнительные часы квалификации/источников (схемы Telegram).**

- У группы с доказанной неактивностью / слишком малым размером / несовпадением языка допустимо отложить повторный native-read, когда `source_checked_at` моложе 7 дней и версия свидетельств актуальна. После получения доступа приоритетный reread: 24 ч от `ready_at`, если снимок был до вступления. Основания: [community_first_telegram_adapter.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/community_first_telegram_adapter.py#L196-L206) · [community_first_telegram_adapter.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/community_first_telegram_adapter.py#L331-L448).
- Снимок языкового покрытия: <30 мин от `source_checked_at`, уникальные подтверждённые ID. Семантический cache 60 дней с соответствующим fingerprint/model prompt, отдельное изменившееся evidence не чаще 24 ч, claim 2 мин; HTTP SDK timeout 20 с, `max_retries=0`. Retryable ошибка — backoff 15→360 мин, ошибку не записываем как отказ аудитории; истёкший cache не инвалидирует settled verdict. [telegram_search_rotation.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_search_rotation.py#L98-L144) · [telegram_audience_semantic_fit.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_audience_semantic_fit.py#L49-L50) · [telegram_audience_semantic_fit.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_audience_semantic_fit.py#L305-L412) · [telegram_audience_semantic_fit.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_audience_semantic_fit.py#L534-L597).
- Native: cooldown от `last_attempt_at`; next due учитывает сохранённый срок и общую паузу FloodWait исследовательской сессии. 6 ч только для обычного (не prospect-only) прохода с подтверждённым дефицитом и завершённой попыткой в текущем scope. Ошибка/прерывание — обычный 24 ч guard, FloodWait по сроку Telegram; пауза не no-fit. Similar transfer после max(last attempt,last release)+6 ч, hub — после last release+6 ч (первая порция сразу). TTL обоих резервов от `saved_at`. [community_first_telegram_adapter.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/community_first_telegram_adapter.py#L1153-L1231) · [telegram_native_flood_wait.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_native_flood_wait.py#L27-L65) · [telegram_similar_channels.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_similar_channels.py#L80-L117) · [telegram_hub_reserve.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_hub_reserve.py#L95-L161).
- Ручной ordinary search `QUEUED/RUNNING` 30 мин, истёкший QUEUED → EXPIRED, прерванный RUNNING на новом claim → FAILED; после завершения/провала 15 мин либо более поздний подтверждённый срок источника. Операторская web-заявка долговременная, ждёт первое доступное окно с действующим scope; не подменять её ordinary TTL. Source-check report RUNNING отмечает partial/failed после 30 мин; отдельная пауза 15 мин. [telegram_search_requests.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_search_requests.py#L19-L24) · [telegram_search_requests.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_search_requests.py#L115-L145) · [telegram_search_requests.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_search_requests.py#L196-L230) · [telegram_searxng_priority.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_searxng_priority.py#L155-L209) · [telegram_source_check.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_source_check.py#L257-L276).
- SearXNG: клиент ограничивает полный запрос `asyncio.timeout(8)`; внутренний движок `request_timeout=4`, `max_request_timeout=5` с. Сетевая пауза сервиса 24 ч (429) / 48 ч (401/403); движок 24 ч (rate limit), 48 ч (denied/CAPTCHA), 6 ч (unavailable); более долгий Retry-After имеет приоритет. Веб-резерв не имеет найденного age TTL; новый scope инвалидирует прежние данные. Proof Tavily строго моложе 600 с от preview. [telegram_searxng_client.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_searxng_client.py#L414-L440) · [settings.yml](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/infra/searxng/settings.yml#L37-L38) · [telegram_searxng_limits.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_searxng_limits.py#L10-L83) · [telegram_searxng_reserve.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_searxng_reserve.py#L90-L182) · [telegram_candidate_pilot.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_candidate_pilot.py#L706-L747).
- Реальный A/B: соседние окна `[start,end)` по 6–24 ч, 1–31 пара, start now..now+24 ч UTC; B требует остаток окна ≥15 мин для проверки, ≥30 мин для сбора+проверки. Shadow 7 суток от начала; смена версии прекращает новые наблюдения. Отчёт поиска 30 дней; 72 ч учёта новых каналов от первой регистрации — аналитические окна, не интервалы действий. [telegram_search_ab.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_search_ab.py#L35-L99) · [telegram_search_ab.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_search_ab.py#L128-L141) · [telegram_searxng.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_searxng.py#L153-L198) · [telegram_search_shadow.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_search_shadow.py#L43-L85) · [telegram_channel_discovery_window.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_channel_discovery_window.py#L38-L62) · [telegram_discovery_stage_queue.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_discovery_stage_queue.py#L345-L359).

#### Три разные проверки внутри этапа 2А

Новое публичное имя — кандидат, а не подтверждённая
площадка: `RESEARCH_ONLY`, неизвестные аудитория/доступ; разрешение Telegram ID,
типа и проверки native обязательны. Неизвестный ответ, недоступность или
изменение контекста сохраняют/откладывают решение; отрицательная оценка
аудитории хранится и не запрашивается снова без основания для пересмотра.
При подтверждённом решении аудитории повторно проверяем актуальную цель, язык
и права, не тратим новый LLM-вызов на ту же оценку. Для групп проверяем размер,
активность, язык и доступ до квалификации; право вступить и право писать
раздельны. Оценка новой аудитории может использовать LLM по текущим бюджетам;
дешёвый поиск ссылок не делает её бесплатной. Пригодность конкретной цели
и совпадение с разрешённым планом/аккаунтом проверяются отдельно;
конкретная цель передаётся в writer только после проверки этапа подготовки.
[Код обогащения и проверки](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/community_first_telegram_adapter.py#L1726-L1976).

**Наблюдение и эксперимент.** Пассивный shadow записывает попытки текущего A
и советы B, не результаты исполнения B; смена версии останавливает новые
замеры. Реальный A/B — отдельно разрешённое расписание с одним вариантом
на окно, общими бесплатными источниками, проверкой границ окна и бюджета;
нет отдельных hub-probe и платного поиска. Деплой не включает эксперимент.
Сохранённое неполное наблюдение нельзя объявлять победителем; прирост
меряем уникальными Telegram ID новых пригодных сообществ, а не числом ссылок,
постов или черновиков.
[Механизм и статус наблюдения](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/docs/context/TELEGRAM_SEARCH_SHADOW.md).

</details>

<details>
<summary>3. Прогноз и подбор автора</summary>

### Как работает пул аккаунтов

```mermaid
flowchart TD
    INPUT["Цель, срок, бюджет, допустимый CAC"] --> Q["P1/P2: расчёт вариантов и проверка исходных данных"]
    FACT["Проверенные тариф, конверсия и допустимая ёмкость"] --> Q
    Q --> SAVE["Предпросмотр / явно сохранённая версия плана без полномочий"]
    subgraph LEGACY["Действующий Telegram-контур"]
        M["Основной подключённый автор и действующий мандат"] --> TARGETS["Штатный поиск: уникальные цели; для пилота native < 30 мин, group context < 24 ч; identity check < 24 ч"]
        TARGETS --> OPT{"Проект допущен к пилоту подбора и владелец его разрешил?"}
        OPT -- "Нет" --> ONE["Основной автор"]
        OPT -- "Да" --> QUOTA{"Единая read-only квота проекта: rolling 24 ч, живые тексты/резервы/исходы; более строгий плановый предел"}
        QUOTA -- "Известный полный лимит / неизвестно; цели не измерены" --> WAIT
        QUOTA -- "Есть место" --> COMP["Сравнить один и два профиля; sender deadline min(expiry, checked_at + 15 мин), включая P4; connect/check 20 с + disconnect 3 с; sweep 65 с / lease 2 мин"]
        COMP --> GAIN{"Права проверены и есть дополнительный допустимый слот?"}
        GAIN -- "Нет" --> ONE
        GAIN -- "Данных недостаточно; stale native / sender / иная причина" --> WAIT["Не назначать дополнительного автора; показать наблюдаемые причины, не запускать новый поиск по GET"]
        WAIT --> ONE
        GAIN -- "Да" --> ASSIGN["Временное назначение второго автора на цель; min дедлайнов, не более 24 ч"]
        ASSIGN --> BIND{"Точное назначение и доказательства действуют до и после генерации?"}
        BIND -- "Нет / истекли / неизвестно" --> STALE["Не давать право отправки; сохранить UNKNOWN если не доказано отсутствие вызова"]
        BIND -- "Да" --> FINALCAP{"Финальный пересчёт той же квоты под проектной блокировкой до сохранения"}
        FINALCAP -- "FULL / BUSY / UNKNOWN" --> WAIT
        FINALCAP -- "Есть место" --> POOL["Приватный черновик без права отправки"]
        ONE --> DRAFT["Обычная подготовка"]
    end
    subgraph DESIGN["Отдельный P3–P8: в main, не подключён к боевому legacy"]
        P3["P3: пул проверенных сессий; login TTL 10 мин, identity check < 24 ч"] --> P5["P5: 0–3 профиля; срок review min доказательств, стратегии, плана и снимка"]
        P4["P4: допустимый каталог целей и evidence ≤ 24 ч"] --> P5
        SAVE -. "Проверенная версия входа" .-> P5
        STRATEGY["Совместимая проверенная гипотеза и её версия"] --> P5
        P5 --> P6["P6: назначение / пауза; hold 14 дн default, предупреждения 11/13 дн; resume review ≤ 1 ч"]
        P6 --> P7["P7: отдельный мандат, policy ≤ 24 ч, exact approval ≤ 1 ч; final gate, hold и квитанции"]
        P7 --> P8["P8: изолированная синтетическая приёмка"]
    end
```

#### Предварительный расчёт P1

Рассматриваются варианты от нуля до доступного числа совместимых
  профилей. Сравниваются результат, стоимость, CAC и дополнительная ёмкость
  при достоверных данных. Максимизируется ожидаемый результат, затем
  минимизируются стоимость и число профилей; неизвестная конверсия, цена
  или ёмкость не заменяются догадкой.

#### Снимок и прогноз P2

Предпросмотр читает текущие сведения; сохранение версии не изменяет мандат,
не назначает аккаунты, не запускает поиск, генерацию или расход
(`execution_authorized=false`).
- **Действующий контур:** плановый воркер после обновления возможностей запускает
  SearXNG и отдельный подбор автора, затем обработку AutoResearch и обычную
  подготовку/исполнение. Регистрация аккаунта не разрешает автоподбор.
  Допуск пилота ограничен проектом/владельцем; требуется явное разрешение
  на подбор. Сравнение учитывает каналы, ответы и самостоятельные сообщения
  в группах (одна группа — одно место), свежую цель и права, совместимость,
  общий проектный предел, бюджет и расписание. Языки задаёт проект, а не
  автор. Неизвестные права, занятая цель или необходимость вступить не дают
  прироста. Пилотное назначение даёт только приватный черновик на конкретную
  цель, не право вступить, отправить текст или изменить профиль. Обе ветки
  подготовки расходуют одну проектную квоту. Подбор использует тот же
  read-only расчёт: при исчерпанной квоте или неопределённой ёмкости не начинает
  проверки доступа и генерацию; среди лимитов учитывается более строгий
  подтверждённый плановый предел. Снимок не бронь. Перед writer остаётся
  повторная проверка назначения и квоты под блокировкой.
  В пилоте fallback на P4 не продлевает sender access: допустимо только
  до min исходного expiry и checked_at +15 мин; свежий доступ не продлевает
  native-снимок. GET показывает текущие причины отсева отдельно от прошлого
  поиска; если сбор пропущен, счётчики неизвестны. Новый таймер или новый
  поиск не добавлены. [Проверка срока](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/main/app/workspace_pool_targets.py)
  · [read-only view](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/main/app/workspace_pool_allocation.py).
  Это не универсальный автоматический пул.
  [Общий расчёт квоты](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/main/app/telegram_draft_capacity.py)
  · [ограничения пула](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/main/app/workspace_pool_limits.py).
- **P3–P8:** #678/#679/#680/#683/#684/#685 смёржены в main. Закрытые
  операторские слои по умолчанию выключены; P6/P7 работают в отдельном
  внутреннем контуре. Один проверенный набор гипотез переиспользуется при
  совместимости с планом, а не генерируется заново на каждого автора.
  При отсутствии совместимой стратегии P5 создаёт запрос на проверку,
  не LLM-вызов. Логический `RESERVED` не равен действующему аккаунту;
  освобождение после очистки/сверки, атомарная бронь расходов и квитанции
  проверены синтетически. Реальные адаптеры и переход legacy в этот контур
  ещё не подтверждены.

Основания: [P1](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/project_growth_planner.py#L218-L363),
[P2 API](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/customer_growth_plan_routes.py#L224-L359),
[порядок воркера](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/autonomous_growth_worker.py#L87-L119),
[подбор автора](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/workspace_pool_allocation.py#L117-L170),
[сверка назначения](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/workspace_pool_allocation.py#L357-L469),
[P5](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/docs/context/PROFILE_ALLOCATION_P5.md),
[P8](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/docs/context/TELEGRAM_ACCEPTANCE_P8.md).

</details>

<details>
<summary>4. Контекст writer, характер и профиль</summary>

### Контекст Telegram writer, характер и профиль

```mermaid
flowchart TD
    FACTS["Подтверждённые факты продукта"] --> CONTEXT["Контекст конкретной проверенной цели"]
    TARGET["Выбранная цель после проверок допуска и ёмкости"] --> CONTEXT
    CONTEXT --> VOICE{"Включён persisted voice writer?"}
    VOICE -- "Нет: production на 2 января" --> ADAPT["Адаптивный контекст автора из фактов и сообщества"]
    VOICE -- "Да: отдельный opt-in" --> ACTIVE["Актуальная активная версия характера"]
    ADAPT --> INPUT["Собрать фактический вход v18.6"]
    ACTIVE --> INPUT
    PLAN["Язык, политика, память, отзывы, контекст поста/группы"] --> INPUT
    INPUT --> CACHE{"Есть точный сохранённый результат? Кэш по входу, не по таймеру"}
    CACHE -- "Да" --> CHECK["Проверить результат"]
    CACHE -- "Нет, попытка разрешена" --> LLM["Одна генерация: интент, приём, текст, creative_plan; технический timeout провайдера не задаёт новый бизнес-допуск"] --> CHECK
    CACHE -- "Неясная прежняя попытка" --> WAIT["Таймаут или неизвестный исход → не повторять вслепую / не освобождать слот автоматически"]
    CHECK -- "Прошёл" --> DRAFT["Текст и происхождение результата"]
    CHECK -- "Не прошёл" --> FAIL["Отказ с причиной, без отправки"]
    FACTS -. "Отдельный контур профиля" .-> PROFILE["Пакет профиля, просмотр и отдельное согласование"]
    PROFILE --> STORYGEN["Истории: snapshot профиля ≤ 24 ч; gen ≤ 3/24 ч, резерв job 5 мин; предпросмотр"]
    STORYGEN --> STORY{"Есть согласие? ≥72 ч от публикации/зарезервированной попытки; ≤3/7 дн, ≤10/30 дн?"}
    STORY -- "Нет" --> STORYWAIT["Ждать квоту / согласие, не публиковать"]
    STORY -- "Да" --> STORYSEND["SENDING; окончательный допуск Telegram; без результата через 3 мин → UNKNOWN, резерв не снимать"]
```

- В выпущенной конфигурации `ab2aac6a` выбран **v18.6**, флаг
  `telegram_writer_v18_enabled=true`; `persisted_voice_writer_enabled=false`
  во всех трёх проверенных runtime ([штатный деплой](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/actions/runs/53289088940)).
  Фактический payload содержит компактное позиционирование продукта,
  адаптивный контекст автора, заголовок и описание сообщества (до 220 символов
  описания), краткое обоснование соответствия аудитории (до 140), цель,
  выбранный язык, политику и память (до 700). Для группы учитываются регистр
  и недавние начала собственных сообщений; для отдельных целей — поддерживаемое изображение и связанный контекст при нужных условиях. Подходящие оценки
  владельца передаются как редакторские предпочтения, не как факты продукта.
  Полного рейтинга ICP и проверенного снимка фактического профиля в этом
  payload нет; их безусловную передачу не считаем реализованной.
- Целевая постоянная версия характера генерируется из фактов продукта и
  портретов ЦА. Сервис сохранения/активации версии и opt-in для writer
  существуют, но при подтверждении карточки возможна лишь отдельная
  бесплатная резервация задания; модель запускается отдельным разрешённым
  worker с бюджетом. Активация и использование версии — отдельные факты.
#### Генерация профиля Telegram — этап 2В

Для привязанного аккаунта существуют отдельные создание и
  редактирование пакета, просмотр, согласование, применение и откат.
  Истории: выбор профиля/портрета, генерация, просмотр, публикация после
  явного согласования и проверки квоты. Локальный ритм — не чаще раза в
  72 часа на аккаунт, окончательный допуск у Telegram. Генерация медиа
  не означает применение; успешное применение не означает, что снимок
  профиля передан обычному writer. Полная автоматизация профиля и связка
  активного профиля/полного ICP с writer — целевая интеграция, не
  подтверждённый основной путь.


Технические таймеры истории, отличные от частоты публикаций: snapshot 24 ч; максимум 3 генерации/24 ч, job reservation 5 мин; SENDING без результата ≥3 мин → UNKNOWN. Срок видимости 24 ч. Transport RPC 35/15/5/45/30 с для отдельных стадий, image 190 с, check 40 с, внешний budget 235 с; не одно общее время исполнения пользовательского сценария. Telegram cooldown по ответу; fallback 1 ч (active/flood/generic) или повторная проверка через 24 ч (premium/weekly/monthly). [telegram_visual_stories.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_visual_stories.py#L30-L38) · [telegram_visual_stories.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_visual_stories.py#L327-L335) · [telegram_story_limits.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_story_limits.py#L8-L57) · [telegram_story_publication.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_story_publication.py#L187-L187) · [telegram_story_transport.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_story_transport.py#L111-L244) · [telegram_story_image.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_story_image.py#L134-L184).

[Фактический вход и optional persisted voice](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/action_drafting.py#L555-L710),
[кеш, один вызов и проверки](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/action_drafting.py#L737-L845),
[резервация характера](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/customer_funnel.py#L360-L377),
[пакет профиля](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/customer_channel_routes.py#L795-L976),
[истории](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_visual_story_routes.py#L114-L150) и
[лимиты историй](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_story_limits.py#L14-L33).

</details>

<details>
<summary>5. Подготовка, вступление и публикация</summary>

### Подготовка, вступление и публикация

Вступление — самостоятельная разрешённая операция, не согласование текста.
Кандидат для вступления должен быть подтверждённой публичной группой или
обсуждением конкретного поста канала. Для автоматической отправки условия
коммерческих правил строже, чем для подготовки при ручном согласовании.

```mermaid
flowchart TD
    NEED["Проверка: требуется вступление"] --> GRANT{"Активный проект, мандат и отдельное право вступать?"}
    GRANT -- "Нет" --> STOP["Не вступать"]
    GRANT -- "Да" --> FACT{"Публичная цель, native-свидетельство ≤ 24 ч, подтверждённая аудитория и отсутствие запретов?"}
    FACT -- "Нет" --> STOP
    FACT -- "Да" --> MODE{"Ручное согласование текста?"}
    MODE -- "Да" --> RECHECK
    MODE -- "Нет" --> RULES{"Прямое соответствие, разрешены продвижение и участие?"}
    RULES -- "Нет" --> STOP
    RULES -- "Да" --> RECHECK{"Повторная проверка прав, ID, цели: <3 попыток / день UTC; ранее не было попытки project+destination?"}
    RECHECK -- "Нет или неизвестно" --> STOP
    NEED -. "Отдельный ручной linked join" .-> INTENT{"Явное подтверждение, intent <20 мин от создания, точные channel_id/linked_chat_id, актуальные права и собственный дневной лимит?"}
    INTENT -- "Нет" --> STOP
    INTENT -- "Да, в пределах собственного лимита" --> JOIN
    RECHECK -- "Да" --> JOIN["Запросить вступление"]
    JOIN --> RESULT{"Доступ подтверждён?"}
    RESULT -- "Нет или неизвестно" --> HOLD["Ожидание / сверка без слепого повтора; новый день не доказывает отказ"]
    RESULT -- "Да" --> TARGET["Проверить конкретную цель, активность, язык и возможность писать"]
```

Лимит попыток вступления — три на проект за календарный день UTC;
ограничение и исход хранятся независимо от разрешения. При отсутствии
содержательной реплики в группе (в том числе после служебного сообщения)
подготовку откладываем. Дополнительный автор пилота не вступает.
[Проверка допуска](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_autonomous_membership_recovery.py#L212-L370).

```mermaid
flowchart TD
    TARGET["Свежая цель и действующий план: канал / ответ / группа"] --> FILTER{"Доступ, язык и контекст пригодны? Канал: пост ≤ 14 дн; reply группы: исходное сообщение < 24 ч; нет дубля или запрета?"}
    FILTER -- "Нет или неизвестно" --> WAIT["Пропустить с причиной, без writer"]
    FILTER -- "Да" --> CADENCE{"Применимые cooldown до writer: 90 мин аккаунт; тот же канал 24 ч + 2 поста (auto); группа — новая реплика <24 ч; pilot standalone ≥72 ч?"}
    CADENCE -- "Нет / неясно" --> WAIT
    CADENCE -- "Да" --> RANK["Общий отбор, актуальная цель и допустимый автор"]
    RANK --> OLD{"Новый текст или проверенный сохранённый? Reply устаревает при prepared/message age ≥24 ч; замена review-only ≥24 ч от touch + новая реплика"}
    OLD -- "Подходит прежний текст" --> ONLY
    OLD -- "Новый текст или допустимая замена" --> CAP{"Финальный пересчёт под блокировкой: квота 1–10 (default 1) / rolling 24 ч, тот же расчёт что в подборе пула; live drafts могут жить дольше"}
    CAP -- "Нет, неизвестно или занято" --> WAIT
    CAP -- "Да" --> WRITER["Проверки и writer v18.6: один текст или подходящий кэш"]
    WRITER --> OK{"Текст и план прошли проверки?"}
    OK -- "Нет" --> REJECT["Сохранить причину; неизвестный вызов сверить"]
    OK -- "Да" --> SAVE["Сохранить действие и текст, архивировать заменяемый при необходимости"]
    SAVE --> ONLY{"Это приватный черновик без полномочий?"}
    ONLY -- "Да" --> PRIVATE["Только просмотр; нет отправки"]
    ONLY -- "Нет" --> REVIEW{"Ручная политика согласования?"}
    REVIEW -- "Да" --> APPROVE["Владелец подтверждает точные текст, цель и отправителя"]
    REVIEW -- "Нет" --> AUTO{"Отдельное актуальное разрешение автоматической отправки?"}
    AUTO -- "Нет" --> HOLD["Не отправлять; ждать подтверждения, retry_at или сверки"]
    AUTO -- "Да" --> SENDCHECK
    APPROVE --> SENDCHECK{"Актуальны права/цена/цель/текст и cadence (90 мин, канал 24 ч + 2 поста)? Client-owned: проект 1 мин, дубль 24 ч, max 10/24 ч и auto cap"}
    SENDCHECK -- "Нет или неизвестно" --> HOLD
    SENDCHECK -- "Да" --> SEND["Отправка; до вызова фиксируется попытка"]
    SEND --> RECEIPT{"Квитанция Telegram, в том числе после таймаута"}
    RECEIPT -- "Подтверждено" --> PUBLISHED["ID, ссылка, статус подтверждённой отправки"]
    RECEIPT -- "Доказан отказ" --> FAILED["Сохранить причину отказа"]
    RECEIPT -- "Неизвестный исход" --> RECONCILE["Сверить до любой повторной отправки; истечение таймера не отменяет неопределённый исход"]
```

- **Квота #752** (`e1b58a2a`) применяется до writer в обычной клиентской
  ветке, ручной подготовке и пилоте пула. За скользящие 24 часа места
  занимают подтверждённые отправки, неизвестные результаты и действующие
  пригодные/зарезервированные тексты. Подтверждённая отправка не считается
  вместе с тем же черновиком дважды. Лимит общий по проекту, не на аккаунт;
  блокировка удерживается до записи результата. В кандидате на `e8ecee0f`
  подбор автора использует тот же расчёт без брони: FULL (известный ноль)
  или UNKNOWN (остаток не определён) прекращает сравнение до проверок
  доступа; финальный пересчёт под блокировкой по-прежнему обязателен.
  Отдельный `RESEARCH_ONLY`
  preview не является очередью публикаций. Для проверенной групповой
  замены старое действие архивируется атомарно только при сохранении
  нового; неизвестный исход нельзя считать освобождённым местом.
- **Отправка:** по умолчанию у клиента `REQUIRE_APPROVAL`. `AUTO`/`ENABLED`
  разрешают соответствующий канал/транспорт, но не означают `AUTOMATIC`
  policy; автоматическая ветка требует отдельного мандата и актуального
  допуска. Свежая проверка учитывает права конкретного подключённого
  аккаунта, действующий язык, исходную цель и отсутствие запрета.
  Отправка проверяется отдельно от подготовки; для платной автоматической
  ветки проверяются бюджет и действующие резервы. У клиента client-owned
  существует жёсткий потолок 10 публикаций за скользящие 24 часа, интервал
  проекта 1 минута и запрет повторения одного контента к той же цели 24 часа;
  для автоматической отправки действует также настроенный предел проекта.
- **Частота и безопасность:** интервал аккаунта — 90 минут между сообщениями,
  между комментариями одного аккаунта в одном канале — 24 часа и не менее
  двух промежуточных постов (альбом — один пост). Учитываются незавершённые и
  неопределённые попытки. Цена группового сообщения проверяется до генерации
  и повторно до отправки; платная или неизвестная цена блокирует отправку,
  оплата Stars не разрешена. Для отдельных пилотов могут действовать более
  строгие интервалы; они не становятся правилами остальных проектов.

Основания: [квота](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_draft_capacity.py#L283-L374),
[обычная подготовка и замена](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/action_drafting.py#L1163-L1270),
[квота автора пула](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/workspace_pool_drafts.py#L308-L331),
[review policy](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_review_policy.py#L1-L28),
[автоматическая отправка](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_client_governance.py#L370-L443),
[send guard](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_client_publishing_impl.py#L1907-L1929),
[интервалы](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_message_cadence.py#L7-L67),
[проверка тарифа](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_paid_messages.py#L17-L46),
[неизвестный исход](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_client_publishing.py#L120-L146).


**Дополнительные часы профиля, вступления и подготовки.**

- Пилот пула: snapshot native <30 мин; точная проверка sender — до min(expiry, checked_at +15 мин), включая P4 fallback, и не дольше срока самой цели. При истечении только действующий штатный probe, источник проверяется в своём контуре. Вызов connect/check до 20 с, disconnect 3 с, общий allocation sweep до 65 с, lease 2 мин. FloodWait — provider seconds либо fallback 1 ч; не сокращаем существующую паузу. Назначение min всех сроков, не более 24 ч от создания; перед/после writer повторная проверка. [workspace_pool_targets.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/workspace_pool_targets.py#L589-L693) · [workspace_pool_allocation.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/workspace_pool_allocation.py#L402-L469) · [workspace_pool_drafts.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/workspace_pool_drafts.py#L186-L283).
- Изолированный P3–P8: P3 login 10 мин, resend ≥1 мин, до 3 starts/1 ч, login RPC 30 с, recheck 1 мин; истёк при verifying → RECONCILIATION_REQUIRED. P4 evidence ≤24 ч; P5 TTL стратегии ≤366 дн и срок review до первого доказанного дедлайна. P6 pause hold default 14 дн (настраивается 1–366 дн), default notices после 11 и 13 дн, resume review ≤1 ч. P7 policy ≤24 ч, exact approval ≤1 ч; исследовательская/синтетическая ветка не даёт прав обычному publisher. [account_pool_login.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/account_pool_login.py#L31-L39) · [account_pool_login.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/account_pool_login.py#L262-L284) · [project_profile_allocation.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/project_profile_allocation.py#L250-L255) · [project_profile_strategy.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/project_profile_strategy.py#L319-L319) · [project_profile_lifecycle.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/project_profile_lifecycle.py#L92-L105) · [project_profile_lifecycle.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/project_profile_lifecycle.py#L658-L706) · [project_profile_execution.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/project_profile_execution.py#L243-L253) · [project_profile_execution.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/project_profile_execution.py#L458-L462).
- Обычный client-owned login TTL 10 мин. Вступление: 3 попытки в календарный UTC-день не отменяют правило одной необратимой попытки на project+destination; новую попытку на тот же peer нельзя обосновать лишь следующим днём. Отдельный клиентский linked-discussion intent до 20 мин. После join — новый target preflight. [telegram_client_publishing_impl.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_client_publishing_impl.py#L62-L68) · [telegram_autonomous_membership_recovery.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_autonomous_membership_recovery.py#L349-L396) · [telegram_membership_control.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_membership_control.py#L180-L221).
- Standalone группы: новая подходящая реплика после предыдущей отправки, <24 ч от published_at; отдельное дополнительное ограничение **только пилота** — ≥72 ч между подтверждёнными standalone проекта в одной группе, вне зависимости от автора. Reply time и обычная 24-часовая квота — не универсальный TTL текста. Замена unbound review-only: ≥24 ч от max(prepared_at,edited_at) плюс новый контекст <24 ч, не заменять LOCKED/APPROVED/UNKNOWN. Recent pool READY/RESERVED/UNKNOWN учитываются в ёмкости за rolling 24 ч; отдельные ограничения неизвестного результата и точного target не снимаются по таймеру. [telegram_group_cadence.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_group_cadence.py#L157-L237) · [telegram_group_draft_history.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_group_draft_history.py#L102-L154) · [telegram_processed_targets.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_processed_targets.py#L40-L68) · [telegram_draft_capacity.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_draft_capacity.py#L172-L237).
- Обычное подтверждение текста не имеет найденного общего TTL; связано с точной версией и final gate. Неизвестная доставка может выйти за rolling24 ч обычного счётчика, но запрет повторить тот же target/claim остаётся. [telegram_draft_capacity.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_draft_capacity.py#L153-L169) · [telegram_client_publishing_impl.py](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/telegram_client_publishing_impl.py#L1775-L1808).

</details>

<details>
<summary>6. Результаты, экономика и AutoResearch</summary>

### Измерение результата, экономика и обучение

```mermaid
flowchart TD
    RECEIPT["Подтверждённая публикация / квитанция"] --> WORK["Работа: факт, канал, время публикации"]
    GOAL["Владелец выбирает источник и целевое событие"] --> CONNECT{"Подключено измерение? Telegram challenge 15 мин; GA/Метрика OAuth state 10 мин"}
    CONNECT -- "Нет" --> UNKNOWN["Результат клиента неизвестен"]
    CONNECT -- "Да" --> TEST["Тест связи отдельно от реальных событий"]
    TEST --> EVENTS["Фактические события / отчёт провайдера с происхождением; GA/Метрика HTTP timeout 12 с, период 30 дней UTC"]
    EVENTS --> MEASURE["Атрибуция, проверка, дедупликация"]
    WORK --> RESULTS["Results: работа отдельно от клиентских результатов, календарные 7/30 дней UTC"]
    MEASURE --> RESULTS
    UNKNOWN --> RESULTS
    LEDGER["Списания клиента, комиссии, резервы"] --> MONEY["Баланс и лимит обязательств"]
    LEDGER --> COST["Цена результата только при сопоставимых данных"]
    MEASURE --> COST
    LLM["Себестоимость LLM: отдельная оценка записанных ответов"] --> INTERNAL["Внутренний отчёт Partizan"]
    MEASURE -. "При достаточных доказательствах" .-> BASE["Отдельная исследовательская политика, baseline и бюджет"]
    BASE --> TRIAL["Один research-only challenger"]
    TRIAL --> EVIDENCE{"Есть evidence? При оценке trial duration_hours ≤168 ч default (max настройки 2160 ч)"}
    EVIDENCE -- "Нет evidence" --> WAIT["WAITING_EVIDENCE; нет автоматического истечения READY"]
    EVIDENCE -- "Длительность представленных evidence превышает max" --> EXPIRED["FAILED evaluator; не обновлять champion"]
    EVIDENCE -- "Да" --> DECISION["Оценить и сохранить решение"]
    DECISION --> CHAMPION["Версия исследовательского champion"]
    CHAMPION -. "Не автоматическое разрешение" .-> APPLY["Отдельный допуск к исполнению / применению"]
```

#### Показатели кабинета

Факт выполнения и результат клиента — разные ряды. При отсутствии
событий режим WORK показывает подтверждённые публикации и их динамику, а
не число клиентов. В кабинетах используются 7/30 календарных дней UTC;
время штатного поиска Telegram может показываться в МСК. Измерение
учитывает сохранённые привязки эксперимент–событие; исключает явно
тестовые/синтетические записи, для первых регистраций, start и платежей
различает наблюдённые идентификаторы, а визиты считает как записи событий.
Ноль за период не доказывает полноту подключения. Неизвестная сумма,
отсутствие данных или неполнота покрытия не превращаются в измеренный ноль.

Подключение результатов добровольное: сайт с GA4/Яндекс Метрикой — отдельный
отчёт; сайт или бот — авторизованные серверные события с меткой; группа или
канал — подтверждённые вступления по измеримым приглашениям. Тестовый
endpoint проверяет доставку сигнала и не добавляет конверсий. Смена цели
или ключа требует актуальной проверки. Одна ссылка в профиле может
идентифицировать источник в целом, но не каждый комментарий или каждое
открытие профиля. Наличие отметки о подключении не означает фактический
рост или причинный эффект. [Подключение](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/docs/CONNECT_RESULTS.md),
[ревизия цели и проверка сигнала](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/customer_results_connection.py#L86-L248),
[проекция измерения](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/workspace_measurement.py#L33-L138).

#### Лимит расходов на запуск

Growth Balance и лимит расходов ограничивают новые финансовые
обязательства: доступный остаток учитывает списания, комиссии и действующие
резервы; пополнение или просмотр черновика не разрешают кампанию. Для
Meta отдельно нужны доступный бюджет размещения и комиссия, контроль
реальных затрат и сверка квитанций. Подтверждённое размещение, а не
черновик, является фактом выполнения. Цена результата рассчитывается
только при ненулевом числе наблюдаемых результатов, полном учёте расходов
и сопоставимом покрытии источников; это ещё не доказанный прирост/CAC
при неизвестной когорте. Отчёт LLM — внутренняя оценка Partizan, не
клиентские списания и не часть Growth Balance/CAC. Он ограничен явно
разрешёнными проектом/оператором, записанными ответами и тарифами;
отсутствующие или не тарифицируемые ответы не считаются бесплатными.
[Бюджет и сверка Meta](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/docs/META_BUDGET_CONTROLS.md),
[цена результата и покрытие](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/workspace_measurement.py#L97-L138),
[границы LLM-отчёта](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/docs/WORKSPACE_LLM_COSTS.md).

#### Подтверждение действий в кабинете

Просмотр, смена фильтров/периода, предварительный расчёт, выбор версии
объявления или источника результата не подтверждают внешнее действие.
Ручное согласование относится к конкретной версии действия. Пауза / возобновление
проекта — отдельное подтверждение; действующие внешние обязательства и исходы
сверяются отдельно. Новый бюджет, запуск рекламы, подключение аккаунта или
вступление требуют соответствующих полномочий.

#### AutoResearch — отдельный контур, не безусловное автоизменение продукта
Требует настроенной политики, незапрещённого режима, baseline и
доступного исследовательского бюджета; существующий READY challenger
ожидает доказательств. Очередной sweep может подготовить один вариант
research-only; отдельное реальное исполнение требует действующих
полномочий и прохождения проверок (платные кампании в этом исследовательском
исполнителе запрещены). Оценка trial может записать нового champion,
но не доказывает применение нового характера, профиля, поиска или
промпта в основном writer. Перенос результатов в активные конфигурации
требует отдельного подтверждённого перехода. Оценка владельца относится
к версии текста, в следующий черновик могут попасть до четырёх подходящих
отзывов; не считать их конверсиями.

P9a/P9b смёржены (#686/#687); P9c/P9d остаются открытыми PR (#688/#689).
P9a/P9b не превращают существующие события в зрелую боевую когорту автоматически.
P9b — операторский read-only адаптер одного отдельно разрешённого проекта,
выключен по умолчанию; текущие наблюдаемые агрегаты неполны, без закрытого
окна учёта, реальных P7-квитанций, полной привязки к стратегии и расходов.
В ответе `cohort_complete=false`, `actual/proposed_customers_per_action=null`,
`planning_evidence_approved=false`, `execution_authorized=false`.
Нет доказательства подключённого автоматического обучения для FemDom.

[Штатный research sweep](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/growth_autoresearch_loop.py#L93-L163),
[допуск исследовательского исполнения](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/growth_autoresearch_execution.py#L124-L189),
[оценка и сохранение champion](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/app/growth_autoresearch.py#L194-L267),
[контракт P9b](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/ab2aac6a7cd6e3b86e4f3869f79f25f6e4b5c7b9/docs/context/GROWTH_RESULT_SOURCE_P9B.md).

</details>

<!-- PARTIZAN_PIPELINE_END -->

## Product direction

The full product vision, agent architecture, MVP scope and development roadmap are documented here:

- [Product Vision & Action Plan](docs/PRODUCT_PLAN.md)
- [Current Implementation Status](docs/CURRENT_STATUS.md) — what is already in `main`, what remains open, and the next order of work.
- [Meta Ads MVP — Partizan account and direct billing without Stripe Issuing](docs/META_ADS_MVP.md) — accepted design; implementation and live billing verification remain open.
- [Stripe Issuing — Post-MVP](docs/GROWTH_BALANCE_ISSUING_POST_MVP.md) — project cards and financial isolation; backlog [#160](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/issues/160).
- [B2B Outbound — Post-MVP](docs/B2B_OUTBOUND_POST_MVP.md) — planned company/decision-maker data layer and standalone Email acquisition; backlog [#604](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/issues/604).
- [Community Distribution Execution Plan](docs/COMMUNITY_DISTRIBUTION_EXECUTION_PLAN.md) — canonical Telegram/Reddit execution rollout, publisher modes, capability model and linked GitHub phase issues.
- [Repository Boundary](docs/REPOSITORY_BOUNDARY.md) — external products are dependencies, not implicit write targets.
- [Production Runtime](docs/PRODUCTION_RUNTIME.md)
- [Generic Growth Runner](docs/GENERIC_GROWTH_RUNNER.md)
- [Isolated Growth Sandbox](docs/GROWTH_SANDBOX.md)
- [Marketing Intelligence](docs/MARKETING_INTELLIGENCE.md) — pinned marketing methodology for product intake, ICPs, evidence-backed audience discovery, creative drafting and bounded outreach.
- [Customer Autopilot Bridge](docs/CUSTOMER_AUTOPILOT.md) — existing customer bridge and execution dashboard; the accepted Meta MVP uses Partizan-managed billing, while the implemented self-service customer connection is documented separately.

## MVP distribution scope

The channel-first MVP focuses on Telegram, Meta Ads (Facebook / Instagram), Reddit and TikTok, with Instagram community distribution documented separately.

**Meta Ads decision — 8 November 2026:** the client funds Growth Balance; Partizan manages its own ad account and pays Meta through an account-supported payment method. Stripe Issuing is Post-MVP. [Canonical scheme and implementation gaps](docs/META_ADS_MVP.md).

**Post-MVP:** [B2B Outbound / Email](docs/B2B_OUTBOUND_POST_MVP.md), including company/contact data and B2B/B2C/BOTH segmentation, is a future module and is not a current MVP launch requirement.

The production runtime uses the current distribution domain end to end:

```text
Product + ICP
  → Audience Intelligence
  → Distribution Opportunities
  → platform-aware tactics
  → DistributionAction + Experiment
  → execution adapter
  → distribution analytics / CAC / ROAS
  → Distribution Growth Manager
  → learning memory
  → next portfolio
```

The earlier pre-distribution `ChannelHunter → GrowthPlay → ExecutionPackage → legacy analytics` HTTP loop was retired after the repository-wide pre-launch audit. Historical Alembic migrations and SQLAlchemy model metadata are intentionally retained for schema continuity.

## North-star product principle

**Execution over recommendations.**

Partizan Bot should evolve from “here is what you could do” to **“here is what I found, what I launched, what worked and what I am doing next.”**

## Browser surfaces

The public marketing site is served at `/`. Customer onboarding, the optional `$49` Acquisition Plan and Growth Balance execution setup live at `/start`. The advanced/operator workspace remains at `/app`.

The customer sees Product Understanding and a real evidence-backed acquisition opportunity before acquisition funding is required.

After that, the two paid paths are:

- pay `$49` once for the deeper Acquisition Plan research-only upgrade; or
- add Growth Balance only when a concrete recommended move needs paid budget. There is no monthly execution subscription. Partizan's 10% management fee applies only to actual acquisition spend.

Research starts before spend. Funding a paid move can include the deeper Product/ICP/Audience research needed by the workspace, so that customer does not also need to buy the `$49` research-only upgrade.

**Current paid-execution boundary:** Growth Balance funding is not proof that Partizan can spend it. Issue #160 remains open; autonomous paid activation must stay fail-closed while the production provider-spend rail is not ready (`settlement_ready=false`). `/start` and `/workspace` must not promise autonomous paid acquisition before that boundary is satisfied.

The customer surface never exposes provider credentials or the operator key. Customer project access uses an opaque project token; Meta access tokens stay server-side and are encrypted at rest. The operator workspace keeps its existing production operator-auth boundary.

## Generic product growth run

The product-agnostic acquisition CLI is:

```bash
partizan-growth-run \
  --product-id <CONFIRMED_PRODUCT_UUID> \
  --destination-url https://your-product.example
```

Or start from a free-text brief:

```bash
partizan-growth-run \
  --brief-file product.txt \
  --destination-url https://your-product.example
```

If Product Intake asks a material clarification, the runner stops rather than guessing and tells you the exact `--answer field=value` needed. Dry-run is the default. `--execute` invokes only the existing approval + execution-adapter boundary; paid actions still stop at `STAGED` and the runner cannot authorize/activate spend.

See [Generic Growth Runner](docs/GENERIC_GROWTH_RUNNER.md) and the Product Integration Kit in `/app` before enabling real conversion delivery.

## Isolated end-to-end proof

Before involving a real product, the entire internal economics/learning loop can be proven with synthetic data:

```bash
partizan-sandbox-run
```

The sandbox starts a separate localhost Partizan process with in-memory state and mock/unavailable providers, traverses Product → experiment → VISIT/SIGNUP/ACTIVATED/PAID → spend → CAC/ROAS → Growth Manager → learning → next portfolio, then destroys the child process. It refuses `APP_ENV=production` and does not inherit provider/database/operator secrets.

Sandbox output is always synthetic and must not be treated as real dogfood performance. See [Isolated Growth Sandbox](docs/GROWTH_SANDBOX.md).

## Local development

Partizan uses Python 3.12, FastAPI, PostgreSQL, SQLAlchemy/Alembic and pytest.

```bash
cp .env.example .env
make install
make infra-up
make migrate
make dev
```

Open `http://localhost:8000/start` for the customer funnel or `http://localhost:8000/app` for the operator workspace.

Useful commands:

```bash
make test
make lint
make worker-once
```

`make infra-up` intentionally starts only PostgreSQL so normal local development can continue to run the API directly with `make dev`.

## Production-like runtime

The repository ships one application image and runs separate processes from it:

```text
postgres healthy
      ↓
migrate (alembic upgrade head)
      ↓
 ┌────┼─────────────────────┐
 API  paid-control-worker   autonomous-growth-worker
 :8000 provider control     bounded growth sweeps
```

Start the complete stack:

```bash
cp .env.example .env
make runtime-up
make runtime-logs
```

Stop it with `make runtime-down`.

Production/runtime workers are forced to use `RUNTIME_STORAGE=database` and the same container database URL. Paid control never creates spend authorization, increases campaign budgets or restarts paused campaigns; autonomous growth remains bounded by its explicit mandates/delegations and execution-specific controls.

### Paid-control operations

Operational endpoints include:

- `GET /v1/ops/paid-control/sweeps?limit=20`
- `GET /v1/ops/paid-control/lifecycle/{action_id}`
- `GET /v1/ops/paid-control/audit`
- `GET /v1/ops/paid-control/reconciliation`
- `POST /v1/ops/paid-control/reconciliation/{action_id}/sync`

## Health

The API exposes:

- `GET /health` — compatibility liveness;
- `GET /health/live` — process liveness;
- `GET /health/ready` — PostgreSQL-backed readiness.
