# Partizan_bot

**Partizan Bot** — autonomous AI Growth Operator for internet-native products.

**Project continuity:** [current decisions, v18.6, human benchmark and open pipeline issues](docs/context/README.md).
Start there when resuming work; runtime observations are dated separately from implementation plans.

The core promise is simple:

> Give the system a product, a business goal, a budget and a target CAC — Partizan Bot researches audiences, finds concrete distribution opportunities, generates growth experiments, helps execute them, measures outcomes and learns what to scale.

<!-- PARTIZAN_PIPELINE_START -->
## Схема работы Partizan: Telegram

**Причины отбора Telegram по целям · кандидат от 19 декабря 2026.** По завершении поиска сохраняется число уникальных целей с итогом отбора.
Различаем отсутствие доступа, неподтверждённую аудиторию, ограничения плана,
ожидающий текст и уже обработанную цель. Детализация содержит до 50 строк.
Для старых проходов без разбивки сохраняем только известные показатели.

**Групповые тексты для просмотра · кандидат от 19 декабря 2026.** Доступ к группе в Telegram проверяется отдельно от назначения в Partizan.
Только пример с проверенным отправителем и явным ограничением формата
относится к категории «Для просмотра». Нет активного назначения, конфликт
или расхождение с планом остаются причинами ожидания. Права не меняются.

**Поисковые фразы Telegram · кандидат от 19 декабря 2026.** Обычный поиск и выбор RU/EN используют один фильтр тем. Смежные фразы
проверяются до суточного резервирования. При нехватке доступных целей и
непригодных подсказках допустима обычная тема в рамках того же лимита.
Прошлая очередь подсказок и вывод о безрезультатном поиске теряют силу.
История запросов за 7 дней, паузы и уже потраченные лимиты сохраняются.

**Кандидат от 19 декабря 2026 года.** Проверки доступа, пригодные цели,
попытки поиска и подготовленные тексты показаны отдельно. Связь текста с
проходом определяется по плану и исходной записи подготовки. Черновик
прежнего плана можно прочитать без допуска к отправке. Отключение вступлений
не требует нового разрешения на работу от имени отправителя.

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
        Q -- "Не оценено" --> EARLY_NEW{"Аккаунту доступно участие?"}
        EARLY_NEW -- "Да" --> N["Первичное чтение и смысловая оценка"]
        EARLY_NEW -- "Разрешено вступить в группу или обсуждение" --> N
        EARLY_NEW -- "Запрет, ошибка или неизвестно" --> H
        Q -- "Не подходит" --> SKIP["Без чтений и LLM до пересмотра"]
        N --> F{"Аудитория подходит?"}
        F -- "Нет" --> NEG["Сохраняем отрицательное решение"]
        NEG --> SKIP
        F -- "Неясно или ошибка" --> X["Откладываем оценку, не отклоняем"]
        F -- "Да" --> S["Сохраняем подтверждение"]
        Q -- "Подходит" --> EARLY_SAVED{"Сохранённый запрет и свежие права?"}
        EARLY_SAVED -- "Права подтверждены" --> L["Один последний пост и свежие поверхности"]
        EARLY_SAVED -- "Нужно разрешённое вступление" --> JG
        EARLY_SAVED -- "Нет доступа" --> H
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
        E0 --> ES["Генерация историй: текст и медиа"]
        EB --> EP["Установка имени, био, ссылки и аватарки"]
        EA --> EP
        ES --> EH["Публикация историй"]
        EP --> E["Чтение фактического профиля и историй"]
        EH --> E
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
    SAVE --> REVIEW{"Ручной апрув требуется?"}
    REVIEW -- "Да, по умолчанию для клиента" --> HUMAN["Подтверждение точного текста и цели"]
    REVIEW -- "Отдельно разрешён автоматический режим" --> FRESH_SEND
    HUMAN --> FRESH_SEND{"Свежие проверки отправки пройдены?"}
    FRESH_SEND -- "Да" --> FREQUENCY{"Паузы между публикациями соблюдены?"}
    FREQUENCY -- "Да" --> SEND["4. Отправка в режиме канала"]
    FREQUENCY -- "Нет" --> WAIT_SEND["Черновик ждёт следующей допустимой цели или времени"]
    FRESH_SEND -- "Нет или неизвестно" --> REC
    SETUP --> REVIEW
    SETUP --> FRESH_SEND
    SEND --> ACK{"Telegram подтвердил публикацию?"}
    ACK -- "Да" --> PUB["ID, ссылка и статус публикации"]
    ACK -- "Нет или исход неизвестен" --> REC["Разбор ошибки или сверка исхода"]

    PUB -. "Путь читателя" .-> VISIT["Комментарий → профиль → продукт"]
    E --> VISIT
    PUB --> METRICS["Метки, измеримые события и атрибуция"]
    VISIT -. "Только наблюдаемые события" .-> METRICS
    SETUP -. "По желанию владельца" .-> CONNECT["Подключить результаты: выбрать источник и цель"]
    CONNECT -. "Реальные события или отчёт источника" .-> METRICS
    METRICS --> TEST["Базовая версия, гипотеза и тест кандидата"]
    TEST --> EVAL["Оценка доказательств и решение"]
    EVAL --> DECISION{"Условия замены выполнены?"}
    DECISION -- "Да" --> VERSION["Сохранить и применить новую версию"]
    DECISION -- "Нет" --> KEEP["Оставить прежнюю версию"]
    EVAL -. "Выводы и происхождение оценок" .-> MEM
    PUB -. "По желанию владельца" .-> RATING["Оценить публикацию: выбор, замечание или правка"]
    RATING -. "До четырёх подходящих отзывов к следующему черновику" .-> INPUT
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
| Сборка входа LLM | F06/P04/P05: память режется до 700 символов; явный полный ICP и снимок профиля в текущем payload отсутствуют |
| Пул аккаунтов (P3) | Кандидат 17.12: операторские заявки, защищённые сессии поиска и публикации, проверка ID; выключен по умолчанию. Пока без распределения, дополнительных прав и влияния на действующий контур (`ACCOUNT_POOL_P3.md`) |
| Ручной апрув и права аккаунта | Кандидат 30.11: ручной policy отдельно от AUTO/ENABLED, account-specific доступ до обработки поста/композиции; ещё не merged/deployed, детали в `TELEGRAM_REVIEW_AND_WRITE_ACCESS.md` |
| Допуск к автовступлению | P07: в коде есть дополнительные `VERIFIED_ALLOWED` и `allows_promotion=true`; их роль остаётся открытым вопросом |
| Пополнение Telegram и расход LLM | Кандидат от 12.12.2026 проверен на локальных сценариях. Для FemDom остаются открытыми результат штатного цикла и фактическая стоимость повторных вызовов. |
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
<summary>2. Проверка сохранённых целей и пополнение базы Telegram</summary>

```mermaid
flowchart TD
    R["Реестр и ссылки из сохранённых публикаций"] --> A["Подтвердить аудиторию и проверить доступ к цели"]
    A --> D{"Есть пять новых целей с подходящим аккаунтом и активной кампанией?"}
    D -- "Нет" --> N["Расширить поиск с учётом сегментов ЦА"]
    D -- "Да" --> P{"Наступил срок поиска новых площадок?"}
    P -- "Да" --> B["Проверить бесплатные источники"]
    P -- "Ещё нет" --> W["Следующая штатная проверка"]
    B --> S["Сохранить новые сообщества для проверки"]
    N --> S
    S --> A
```

**Кандидат от 18 декабря 2026 года.** В карточке продукта владелец может выбрать
языки поиска сообществ Telegram. Без выбора сохраняется прежний поиск. При RU и EN
недостаток свежих сообществ с текстом на одном языке учитывается отдельно.
Запросы чередуются в пределах одного суточного лимита продукта. В истории видны
язык запроса и счётчики по последним текстам. Права отправителя проверяются отдельно.
Для Telegram-проекта на паузе исправление адреса канала на бота с явным описанием
создаёт новую версию продукта. Одна смена языков поиска не меняет версию.

**Кандидат от 9 декабря 2026 года.** Запас для текущего цикла считается по целям,
для которых подтверждены аудитория и доступ, а настройки проекта и аккаунта позволяют
подготовить новое действие. Обработанные посты и цели с ожидающим действием учитываются
по типу действия. При достаточном запасе штатный worker отдельно проверяет бесплатные
источники. В Activity результат дополнительного поиска показан рядом с итогом проверки целей.

Из описания подтверждённого сообщества и его последнего сохранённого сообщения Partizan
может добавить до трёх новых публичных адресов за проход. У каждого адреса своя проверка
аудитории и прав. Telegram-запросы чередуют сегменты и поисковые формулировки.
После отсечения известных адресов сохраняется ограничение на число площадок для подробного чтения.
Каталог TGStat, если включён, считает новые записи реестра. Повторный импорт известного адреса
даёт нулевой прирост. Платный веб-поиск требует допуска, бюджета и завершённой нативной проверки
без подходящих площадок. Сбой доступа или временная недоступность модели сохраняют кандидата для повтора.

**Кандидат от 12 декабря.** При локальной ошибке доступа к одному каналу чтение
остальных результатов продолжается. Учитываются активные публичные имена.
Очередь завершает обход сохранённых адресов по порядку и соблюдает лимит прямых проверок.
Отрицательная тема требует наблюдений из разных сообществ, а одно совпавшее
слово не исключает поисковую формулировку. Платный резерв расходует очередной
суточный слот на наименее недавно испробованную формулировку и требует пустой
выдачи Telegram для текущей версии продукта и аудитории.

Повторное подтверждение карточки использует сохранённый результат. Предпросмотр
и полное веб-исследование повторно используют результаты одинакового запроса
в течение суток, включая успешную пустую выдачу. Временный сбой провайдера
оставляет возможность снова запустить исследование.

Для подтверждённой площадки достаточно проверить актуальную цель. Неопределённый ответ
о составе аудитории можно пересмотреть при изменении текста, доступного модели, после
паузы в 24 часа. Повтор неизменившегося запроса учитывает уже сохранённый результат либо
ошибку. Для публичной группы с обязательным вступлением разрешённое исследование до
вступления позволяет отдельно установить состав аудитории.

**Изменения от 10 декабря.** При выборе целей для обычных черновиков воркер исключает
обработанные этим аккаунтом посты до ограничения очереди в 12 действий. Активная привязка
аккаунта к кампании продукта учитывается при отборе и повторно проверяется до обращения
к генератору. Для новых площадок оценщик учитывает все поддерживаемые сегменты и выбирает
текстовые примеры из уже прочитанных сообщений. Для канала с обязательным вступлением
в обсуждение проверяются связанная группа и право комментировать конкретный пост.

В кабинете повторный ручной поиск после пустой выдачи использует другую доступную
формулировку по аудитории. При смене продукта или его целевой аудитории первая площадка,
текст и решение владельца должны соответствовать текущей версии карточки.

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
    B -- "Нет" --> ACCESS{"Свежий доступ аккаунта к цели?"}
    ACCESS -- "READY" --> E{"Цель актуальна и подготовка разрешена?"}
    E -- "Да" --> G["Кэш черновика или один вызов v18.6"]
    E -- "Нет" --> HOLD
    ACCESS -- "Нет или неизвестно" --> HOLD["Отложить без генерации и отправки"]
    G --> C{"Текст и creative_plan прошли проверки?"}
    C -- "Нет" --> X["Отклонить черновик с причиной"]
    C -- "Да" --> S["Сохранить действие, план, цель и эксперимент"]
    S -- "Группа, только подготовка" --> GROUP_REVIEW["Владелец просматривает, правит или пропускает текст"]
    GROUP_REVIEW -- "Права подтверждены для той же группы" --> HUMAN
    S -- "Действие допущено к исполнению" --> REVIEW{"Ручной review требуется?"}
    REVIEW -- "Да по умолчанию" --> HUMAN["Человек подтверждает текст и цель"]
    REVIEW -- "Отдельный автоматический policy" --> FINAL
    HUMAN --> FINAL{"Повторная проверка прав и допусков"}
    FINAL -- "Пройдена" --> CADENCE{"Паузы аккаунта и канала соблюдены?"}
    CADENCE -- "Да" --> P["Отправить в разрешённом режиме канала"]
    CADENCE -- "Нет" --> WAIT["Сохранить черновик и показать причину ожидания"]
    FINAL -- "Нет" --> HOLD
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

Кандидат проверяет частоту перед отправкой из кабинета и в плановом воркере.
Между сообщениями с одного подключённого аккаунта должно пройти минимум 90 минут,
даже если проекты или чаты разные. Между комментариями этого аккаунта в одном
канале должно пройти не менее суток. Между целевыми постами должно быть не
меньше двух опубликованных постов. Альбом считается одним постом. В ручном
режиме черновик остаётся в очереди для решения владельца. В автоматическом
режиме воркер проверяет уже известные ограничения до генерации текста и
пропускает цель при блокировке. В кабинете владелец подтверждает точный текст и цель.

Проверка ранее обработанной точной цели перед LLM относится к комментариям и ответам.
Самостоятельный пост не блокируется навсегда из-за прежнего сообщения в той же группе:
writer получает предыдущие собственные вступления, а отправка имеет свои проверки
повтора содержания и частоты.

Кандидат от 02.12.2026 добавляет подготовку сообщения в публичную группу, когда
учётная запись клиента может писать в Telegram, а её права в Partizan ограничены
другими действиями. Для подтверждённой аудитории при ручном ревью воркер может
сохранить текст в очереди. Клиент видит точную группу и текст, может его изменить
или пропустить. Публикация этого варианта заблокирована на сервере.

</details>

<details>
<summary>5. Измерение и AutoResearch: от базовой версии до применённого изменения</summary>

```mermaid
flowchart TD
    GOAL["Results: выбрать продукт и целевое действие"] --> SOURCE{"Откуда приходят результаты?"}
    SOURCE -- "Сайт или бот: события с сервера" --> EVENT["Событие с ключом продукта"]
    EVENT -- "Проверочная отправка" --> DIAG["Статус и время теста в кабинете"]
    EVENT -- "Реальное событие с меткой" --> M["Измеренные результаты по источникам"]
    SOURCE -- "Сайт: GA4 или Яндекс Метрика" --> REPORT["Отчёт по размеченному трафику"]
    REPORT --> M
    SOURCE -- "Группа или канал Telegram" --> JOIN["Вступление по приглашению источника"]
    JOIN --> M
    L["Ссылка, метка и привязка к эксперименту"] --> M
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

У бота контрольная ссылка проверяет передачу метки через `/start`. Тестовые отправки
попадают только в статус подключения. Если несколько комментариев ведут через одну
ссылку в профиле, результат можно отнести к этой ссылке в целом. Оценка владельца
относится к версии опубликованного текста. Для следующего черновика редактор выбирает
до четырёх последних отзывов того же проекта, продукта, канала и типа публикации.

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
### Как Partizan готовит объявление для Meta

```mermaid
flowchart TD
    PRODUCT["Карточка продукта и площадки"] --> PREPARE["Включение Meta в Каналах"]
    PREPARE --> AD["Версия объявления: текст, изображение, кнопка, адрес"]
    AD --> VIEW["Посмотреть объявление"]
    VIEW -. "По желанию" .-> NOTE["Отзыв о версии черновика"]
    AD --> PAUSE["Отдельная подготовка кампании в PAUSED"]
    PAUSE -. "После отдельного платного запуска" .-> VISIT["Переход по ссылке этого объявления"]
    VISIT --> RESULTS["Переходы из Meta в Results"]
    VISIT -. "Бот передал событие с меткой" .-> START["Подтверждённые запуски из Meta"]
```

Включение канала готовит внутренний черновик без списаний. Просмотр и отзыв доступны
до настройки оплаты в Meta. Открытие предпросмотра не считается рекламным
переходом. Запуски Telegram-бота появляются по данным подключённого бота.

Для старых проектов Partizan может взять название и описание из сохранённого ввода владельца. Из рекламного брифа в объявление попадает только описание продукта.

### Предварительный расчёт P1

Кандидат от 17 декабря 2026 года. Отдельная чистая функция сравнивает
ожидаемый результат и стоимость вариантов из доступного числа совместимых
профилей с учётом бюджета, цели, CAC и уникальных возможностей. Не создаёт
назначений и разрешений и не изменяет текущую цепочку исполнения.
Подключение расчёта к данным проекта и кабинету относится к этапу P2.

### Снимок и прогноз P2

Кандидат от 17 декабря 2026 года. В Strategy читается сохранённая цель,
данные о доступных профилях, допустимой ёмкости, факте и кошельке. Отдельно
рассчитывается бюджетный сценарий P1. При недостаточных данных показаны
причины. Явное сохранение записывает только версию плана и её квитанцию.
Прогноз и сохранённая версия не запускают внешние операции. Сведения
о реальной ёмкости и исполнение через пул требуют последующих этапов.

### Показатели кабинета

Для отчёта проекта за 7 или 30 календарных дней (UTC) сервис считает
подтверждённые публикации по дате исполнения до ограничения списка последних
публикаций. Черновики в этот счётчик не входят. Денежный ряд требует сверенной
истории списаний. События атрибуции отображаются отдельно, когда проект
передал данные для соответствующей метрики.

В оформлении V5 крупное число и график на обзоре читают одну метрику
из выбранного периода. При отсутствии событий клиента используется ряд
подтверждённых публикаций. Перемещение по дням выполняется в браузере
и не запускает поиск, оплату или публикацию. Демонстрация Daily English
на публичной странице не подставляется в отчёты проектов.

В изменениях от 16 декабря 2026 года значок очереди учитывает только текущие
черновики, которые сервер разрешает подтвердить. Сообщения на проверке
доступа видны отдельно. Открытие карточки и выбор фильтра не разрешают
публикацию. По умолчанию история показывает подтверждённые отправки за
выбранные 7 или 30 дней по UTC. Записи без даты и другие статусы доступны
через фильтры архива. Время следующего поиска остаётся московским.

Кабинет читает статус измерения при открытии проекта. Предупреждение
о расхождении ссылок и цели ведёт к настройке измерения. Выбор ленты
в предпросмотре Meta не меняет размещения. Четыре этапа на индикаторе
первого запуска группируют существующие шаги продукта, цели, бюджета
и перехода к первой возможности и кабинету. Проверки и подтверждения
сохраняются.

### Лимит расходов на запуск

Владелец проекта может задать накопительный лимит в долларах. Свободная для
новых обязательств сумма равна меньшему из доступного баланса и остатка лимита.
В остатке учитываются подтверждённые расходы, комиссии и действующие резервы.
Пополнение кошелька, смена целевой стоимости привлечения или просмотр черновика
сами по себе не изменяют лимит.

В платных сценариях проверка выполняется до принятия обязательства. В прямом
биллинге Meta резервируются бюджет кампании и комиссия. В автоматической
отправке Telegram резервируется стоимость действия. Для старого проекта с
картой Stripe Issuing, уже использованной для рекламы, или с незакрытой
кампанией наличие внешних обязательств проверяется до установки лимита.

### Подтверждение действий в кабинете

Из обзора и активности открывается отдельный диалог перед паузой или
возобновлением проекта. Текст сообщает, что произойдёт с автоматической
работой и активной рекламой. Изменение статуса отправляется после
подтверждения владельцем.

**P4 · Кандидат каталога (17 декабря 2026).** Отдельный выключенный по умолчанию
операторский read-only слой: разрешённые нейтральные признаки → версия
соответствия продукту/сегменту → сохранённый доступ → запреты и каноническая
история → уникальные цели на одном прогнозном снимке. Сравнение двух
профилей не создаёт публикаций, назначений или затрат. Legacy решения
остаются в исходной области; живой pipeline ещё не читает этот слой.

**P5 · Кандидат распределения (17 декабря 2026).** Сохранённый прогноз →
совместимая проверенная гипотеза → подтверждённые профили/права и уникальные
цели → сравнение 0–3 авторов с общими лимитами и бюджетом. Предпросмотр
не назначает ресурсы. Внутреннее атомарное RESERVED и отдельная логическая
бронь цели не дают права на действие; оформление, освобождение,
финальный мандат, бронь денег и внешние квитанции остаются P6/P7.
Существующий поиск и отправка не изменены.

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
