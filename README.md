# Partizan_bot

**Partizan Bot** — autonomous AI Growth Operator for internet-native products.

**Project continuity:** [current decisions, v18.6, human benchmark and open pipeline issues](docs/context/README.md).
Start there when resuming work; runtime observations are dated separately from implementation plans.

The core promise is simple:

> Give the system a product, a business goal, a budget and a target CAC — Partizan Bot researches audiences, finds concrete distribution opportunities, generates growth experiments, helps execute them, measures outcomes and learns what to scale.

<!-- PARTIZAN_PIPELINE_START -->
## Схема работы Partizan: Telegram

Это **целевая цепочка с отмеченными условиями текущего кода**. Статус реализации
переходов показан после рисунка. Сплошные стрелки передают данные или управление;
пунктир обозначает обратную связь и отдельно подписанный путь читателя.

### Общая цепочка

```mermaid
flowchart TD
    A["Ссылка и описание клиента"] --> I["Чтение, уточнения и подтверждение"]
    I --> B["Структурированная карточка продукта"]
    B --> CG["Гипотезы ЦА, оценки и ранжирование"]
    CG --> C["Приоритетные портреты ЦА"]
    B --> SETUP["Каналы, аккаунт, режим и бюджеты"]

    subgraph SEARCH["2А. Поиск и проверка площадок"]
        C --> M["Запросы, источники и реестр площадок"]
        M --> Q{"Решение для текущего продукта и ЦА?"}
        Q -- "Не оценено" --> N["Первичное чтение и смысловая оценка"]
        Q -- "Не подходит" --> SKIP["Без чтений и LLM до пересмотра"]
        N --> F{"Аудитория подходит?"}
        F -- "Нет" --> NEG["Сохраняем отрицательное решение"]
        NEG --> SKIP
        F -- "Неясно или ошибка" --> X["Откладываем оценку, не отклоняем"]
        F -- "Да" --> S["Сохраняем подтверждение"]
        Q -- "Подходит" --> L["Один последний пост и свежие поверхности"]
        S --> V{"Есть подходящая цель?"}
        L --> V
        V -- "Нет" --> H["Реестр: нет доступной цели или ждём проверки"]
        V -- "Да" --> K{"Наш аккаунт может написать?"}
        K -- "Нужно вступить" --> JG{"Кодовый допуск к вступлению пройден? P07"}
        JG -- "Да" --> J["Вступление и повторная проверка"]
        J --> K
        JG -- "Нет" --> H
        K -- "Нельзя или проверка не удалась" --> H
        K -- "Можно" --> T["Цель: комментарий, ответ или пост в группе"]
    end
    SETUP --> M
    SETUP --> JG

    subgraph VOICE["2Б. Характер и тон"]
        DG["LLM: генерация характера и тона"] --> DS["Сохранение версии характера"]
        DS --> D["Назначение и подключение активной версии"]
    end
    B --> DG
    C --> DG

    subgraph PROFILE["2В. Профиль Telegram"]
        E0["Бриф профиля"] --> EB["Генерация имени и описания"]
        E0 --> EA["Генерация изображения аватарки"]
        E0 --> ET["План историй: тема, срок и периодичность"]
        ER["Текущая аватарка и прошлые истории"] --> ES["Генерация новой истории: текст и медиа"]
        ET -- "Пора подготовить историю" --> ES
        EB --> EP["Установка имени, био, ссылки и аватарки"]
        EA --> EP
        ES --> EH["Публикация историй"]
        EP --> E["Чтение фактического профиля и историй"]
        EH --> E
        E --> ER
    end
    B --> E0
    C --> E0
    D --> E0
    SETUP --> EP
    SETUP --> EH

    T --> DUP{"Повтор обработанного комментария или ответа?"}
    DUP -- "Да" --> X
    DUP -- "Нет" --> TC["Текст, фото, связанный фон и регистр группы"]
    TC --> INPUT["Сборка полного входа для LLM"]
    B --> INPUT
    C --> INPUT
    D --> INPUT
    E --> INPUT
    MEM["Память: замечания и результаты с источниками"] --> INPUT
    CFG["Промпт v18.6 и настройки модели"] --> INPUT
    POLICY["Подключённая политика, если задана"] --> INPUT
    INPUT --> W["3. v18.6: интент, приём и один текст"]
    W --> CHECK{"Структура, текст и план прошли проверки?"}
    POLICY --> CHECK
    CHECK -- "Нет" --> BAD["Отклонение черновика с причиной"]
    CHECK -- "Да" --> SAVE["Сохранение действия, цели, плана и эксперимента"]
    SAVE --> SEND["4. Отправка в режиме канала"]
    SETUP --> SEND
    SEND --> ACK{"Telegram подтвердил публикацию?"}
    ACK -- "Да" --> PUB["ID, ссылка и статус публикации"]
    ACK -- "Нет или исход неизвестен" --> REC["Разбор ошибки или сверка исхода"]

    PUB -. "Путь читателя" .-> VISIT["Комментарий → профиль → продукт"]
    E --> VISIT
    PUB --> METRICS["Метки, измеримые события и атрибуция"]
    VISIT -. "Только наблюдаемые события" .-> METRICS
    METRICS --> TEST["Базовая версия, гипотеза и тест кандидата"]
    TEST --> EVAL["Оценка доказательств и решение"]
    EVAL --> DECISION{"Условия замены выполнены?"}
    DECISION -- "Да" --> VERSION["Сохранить и применить новую версию"]
    DECISION -- "Нет" --> KEEP["Оставить прежнюю версию"]
    EVAL -. "Выводы и происхождение оценок" .-> MEM
    VERSION -.-> CG
    VERSION -.-> M
    VERSION -.-> DG
    VERSION -.-> E0
    VERSION -.-> CFG
```

У характера и тона два исходных смысловых входа: **понимание продукта + портрет ЦА**.
Поиск площадок использует портрет ЦА отдельно. Стрелки в сборку входа LLM — его
данные; один такой вход сам по себе не запускает генерацию. Для комментария также
нужна конкретная цель после проверки дублей.

Интент, приём и один публичный текст v18.6 возвращаются **одним LLM-вызовом**.
Сохранение, проверки и применение — отдельные операции. Создание профиля и аватарки
не запускается заново для каждого комментария. Человеческие оценки, оценки модели
и измеримые события хранятся с разным происхождением.
Изменение промпта оформляется новой версией; замороженные v18.6 и человеческий
бенчмарк сохраняются. На рисунках показаны функциональные результаты и значимые
условия переходов; низкоуровневые API-запросы остаются в коде и инвентаризации.

### Статус связей

| Участок | Что ещё требует проверки или исправления |
|---|---|
| Продукт и обновление зависимых данных | F01–F05: подготовлен PR карточки и ревизий, до мержа/деплоя; P01–P02 требуют проверки актуальных фактов и портретов |
| Сохранённый характер → обычный writer | P03: генерация, сохранение версии и её фактическое использование — разные этапы |
| Генерация и применение профиля | P04: сквозной путь до проверенного состояния аккаунта ещё не подтверждён |
| Цикл историй | Разовая публикация №5 проверена 26.11; генератор с референсами и повторяющееся расписание в обычном worker ещё не реализованы. Одна история в сутки — предложение для пилота |
| Сборка входа LLM | F06/P04/P05: память режется до 700 символов; явный полный ICP и снимок профиля в текущем payload отсутствуют |
| Допуск к автовступлению | P07: в коде есть дополнительные `VERIFIED_ALLOWED` и `allows_promotion=true`; их роль остаётся открытым вопросом |
| Метрики и AutoResearch | P06: наличие сервисов ещё не подтверждает действующий цикл в проекте; путь читателя не означает измеримость каждого перехода |

Полные статусы: [открытые вопросы](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/main/docs/context/OPEN_ISSUES.md).
Основания: [инвентаризация блоков](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/main/docs/context/PIPELINE_BLOCK_INVENTORY.md).

### Подробные схемы

<details>
<summary>1. Разбор продукта, уточнения, портреты ЦА и запасные результаты</summary>

```mermaid
flowchart TD
    A["Материал ссылки и описание клиента"] --> B["Разбор продукта"]
    B --> C{"Получен LLM-результат?"}
    C -- "Да" --> D["Структурированная карточка"]
    C -- "Нет провайдера или ошибка" --> F["Запасной разбор без LLM"]
    F --> D
    D --> Q{"Нужны уточнения?"}
    Q -- "Да" --> U["Ответы клиента"]
    U --> B
    Q -- "Нет" --> P["Проверка и подтверждение карточки"]
    P --> G["Генерация гипотез сегментов"]
    G --> R{"Получен LLM-результат?"}
    R -- "Да" --> S["Оценка и группировка повторов"]
    R -- "Нет провайдера или ошибка" --> T["Запасные шаблонные сегменты"]
    T --> S
    S --> Z["Ранжирование, приоритеты и сохранение"]
```

Запасные ветки существуют в коде. Их показ на рисунке не означает, что интерфейс
уже явно маркирует источник каждого результата. Запасной сегмент не следует
принимать за подтверждённый спрос или вывод той же модели.

</details>

<details>
<summary>2. Реестр, нативный поиск, каталог и допуск платного поиска</summary>

```mermaid
flowchart TD
    A["Портреты ЦА и поисковые формулировки"] --> R["Обновление сохранённых площадок"]
    R --> N["Нативное пополнение при нехватке"]
    N --> C["Каталог при нехватке кандидатов"]
    C --> K{"Есть сохранённые или новые кандидаты?"}
    K -- "Да" --> V["Проверка кандидатов: аудитория и поверхности"]
    K -- "Нет" --> F{"Нативный поиск завершён без подходящих результатов?"}
    F -- "Нет" --> W["Ожидание: ошибка, FloodWait или cooldown"]
    F -- "Да" --> E{"Каталог отключён или нет категории?"}
    E -- "Нет" --> W
    E -- "Да" --> B{"Платный поиск включён и есть бюджет?"}
    B -- "Нет" --> W
    B -- "Да" --> P["Ограниченный платный поиск"]
    P --> V
```

Это схема условий выбора источника, а не требование обращаться к каждому источнику
при каждом запуске. История запросов, cooldown и бюджеты ограничивают повторения.
Ошибка поиска не считается доказанным отсутствием аудитории. Каталожный кандидат
проходит нативную проверку до использования как готовой возможности.

</details>

<details>
<summary>3. Дополнительные условия автовступления из текущего кода — P07</summary>

```mermaid
flowchart TD
    A["Статус JOIN_REQUIRED"] --> B{"AUTO и вступления включены?"}
    B -- "Нет" --> W["Площадка остаётся без готового допуска"]
    B -- "Да" --> C{"Нативная проверка и прямое соответствие аудитории?"}
    C -- "Нет" --> W
    C -- "Да" --> D{"VERIFIED_ALLOWED и allows_promotion=true?"}
    D -- "Нет" --> W
    D -- "Да" --> J["Вступление"]
    J --> R{"Повторная проверка прав успешна?"}
    R -- "Нет или неизвестно" --> W
    R -- "Да" --> T["Цель допустима для подготовки сообщения"]
```

Это раскрытие существующего фильтра, а не утверждение нового правила продвижения.
Предикат также проверяет режим CLIENT_OWNED, точную цель и сведения о разрешении
участия. Соответствие фильтра выбранной логике Telegram остаётся вопросом P07;
влияние на живые площадки этой схемой не установлено.

</details>

<details>
<summary>4. Подготовка действия, отправка и неизвестный исход</summary>

```mermaid
flowchart TD
    A["Выбранная цель и аккаунт"] --> B{"Повтор обработанного комментария или ответа?"}
    B -- "Да" --> OLD["Сверка прежнего действия без новой генерации"]
    B -- "Нет" --> G["Сборка входа и один вызов v18.6"]
    G --> C{"Текст и creative_plan прошли проверки?"}
    C -- "Нет" --> X["Отклонить черновик с причиной"]
    C -- "Да" --> S["Сохранить действие, план, цель и эксперимент"]
    S --> P["Отправить в разрешённом режиме канала"]
    P --> R{"Результат Telegram"}
    R -- "Подтверждён" --> OK["Записать ID, ссылку и статус"]
    R -- "Доказанный отказ" --> F["Сохранить причину отказа"]
    R -- "Неизвестный исход" --> U["Сверить результат до повторной отправки"]
```

Технический статус действия и разрешённый режим проекта не означают обязательное
ручное согласование каждого комментария. Изменение текста или цели снимает прежний
creative_plan. Неизвестный исход не запускает слепую повторную отправку или новую
генерацию для той же цели.

Подготовлена отдельная правка от 25.11.2026 (ещё не merged/deployed): ожидающий
DRAFT/APPROVED experiment резервирует свою Telegram opportunity; остальные
Telegram-возможности проходят прежние gates. Исключения применяются до top-12,
смена play_id не обходит резерв. Старые тексты не отправляются и не удаляются;
режим канала и полномочия не меняются. Подробности: `docs/TELEGRAM_PENDING_DRAFT_SCOPE.md`.

Проверки охватывают структуру результата, creative_plan, ограничения сценария
PROFILE_CLICK и требования подключённой политики, если она задана.

Проверка ранее обработанной точной цели перед LLM относится к комментариям и ответам.
Самостоятельный пост не блокируется навсегда из-за прежнего сообщения в той же группе:
writer получает предыдущие собственные вступления, а отправка имеет свои проверки
повтора содержания и частоты.

</details>

<details>
<summary>5. Измерение и AutoResearch: от базовой версии до применённого изменения</summary>

```mermaid
flowchart TD
    L["Ссылка, метка и привязка к эксперименту"] --> M["Наблюдаемые события продукта и Telegram"]
    M --> B["Базовая версия, цель и бюджет теста"]
    B --> H["Гипотеза и вариант-кандидат"]
    H --> T["Эксперимент"]
    T --> E["Доказательства с источниками"]
    E --> Q{"Данных достаточно?"}
    Q -- "Нет" --> W["Наблюдение в пределах бюджета или ожидание"]
    W --> E
    Q -- "Да" --> V["Сравнение с базовой версией"]
    V --> D{"Условия замены выполнены?"}
    D -- "Да" --> N["Сохранить и применить новую версию"]
    D -- "Нет" --> K["Оставить прежнюю версию"]
    N --> R["История решения и память с происхождением оценок"]
    K --> R
```

Переход по размеченной ссылке, подписка, запуск бота и просмотр истории — разные
события. Они не доказывают измеримость каждого открытия профиля или причинную
связь с отдельным комментарием. Наличие подсистемы AutoResearch не подтверждает
работающий цикл именно в текущем проекте. Сохранённый кандидат также не равен
активной версии характера или профиля.

</details>

<details>
<summary>6. Изменение продукта и обновление зависимых данных</summary>

```mermaid
flowchart TD
    A["Изменение через кабинет или Rescan"] --> B["Новая карточка продукта"]
    B --> I["Пометить зависимые данные устаревшими"]
    I --> C["Пересчитать портреты ЦА"]
    B --> D["Пересмотреть характер и тон"]
    C --> D
    C --> S["Пересмотреть поиск и соответствие площадок"]
    B --> P["Обновить профиль и проверить применение"]
    C --> P
    D --> P
    D --> W["Согласованный вход генератора новой версии"]
    S --> W
    P --> W
```

Это целевая ветка актуализации. В текущем коде часть зависимостей после Rescan
не инвалидируется — F03–F05. Она показана явно, чтобы старая аудитория, старый
характер или старые результаты поиска не выдавались за данные нового продукта.

</details>

<details>
<summary>7. Истории: преемственность образа и периодичность</summary>

```mermaid
flowchart TD
    TIMER["Плановая проверка или разовый запрос"] --> DUE{"Наступил срок и разрешён режим?"}
    DUE -- "Нет" --> WAIT["Ждать следующей проверки"]
    DUE -- "Да" --> REF["Текущая аватарка, био и прошлые истории"]
    REF --> PLAN["Новая тема и текст в характере автора"]
    PLAN --> MEDIA["Генерация медиа с референсом лица и стиля"]
    MEDIA --> QA["Проверить лицо, текст и кадрирование"]
    QA --> REVIEW["Показать точный креатив пользователю"]
    REVIEW --> APPROVE{"Пользователь явно написал «публикуй»?"}
    APPROVE -- "Нет" --> HOLD["Сохранить превью и ждать"]
    APPROVE -- "Да" --> SEND["Публикация согласованного креатива"]
    SEND --> READ["Чтение ID, медиа и срока из Telegram"]
    READ --> SAVE["Сохранить версию, дату и просмотры"]
    SAVE --> NEXT["Рассчитать следующую публикацию"]
    NEXT --> TIMER
```


**Правило пользователя от 27.11.2026:** каждая история публикуется только после
явного «публикуй» для показанного креатива. «Сделай», выбор понравившегося варианта,
общее намерение выложить и включённый канал не заменяют это разрешение.
Расписание может готовить превью; оно не разрешает автоматическую отправку.

Это целевой цикл. Подготовка медиа и разовая публикация не означают, что
повторяющееся расписание уже работает. **Предложение для пилота: готовить одну новую
историю в сутки; после явного «публикуй» — показ на 24 часа.** Частота ещё не согласована и не включена;
время следующей публикации должно храниться явно, с часовым поясом проекта.
Новая история не запускается при каждом комментарии. Режим канала, отключение
историй, ограничения Telegram и явный разовый запрос учитываются независимо.

При каждой генерации нужны фактическая аватарка и последние опубликованные
истории, а также карточка продукта, аудитория и характер. Сохраняем узнаваемое
лицо и образ, меняем сюжет, позу и формулировку; не повторяем предыдущий креатив.
Перед отправкой сохраняем хеш точного медиа и идентификатор операции. Неясный
результат сети сначала сверяем, а не повторяем публикацию вслепую.
Просмотры — сигнал внимания; они сами по себе не доказывают переход в продукт.

26.11.2026 разовая история Nika №5 опубликована и прочитана обратно из Telegram
на release `8185e38d`; срок — до 27.11 23:22 МСК.
[Проверенный результат](audits/2026-11-26-nika-story.md).
Это не проверка автоматического расписания или сквозной интеграции P04.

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
