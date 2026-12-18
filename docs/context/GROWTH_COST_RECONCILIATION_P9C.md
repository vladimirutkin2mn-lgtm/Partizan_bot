# P9c · Сверка наблюдаемых комиссий размещений

Кандидат от 18.12.2026 после P9a #686 (merge `8156ddc9`) и P9b #687
(merge `911533cd`). Оба PR CI 7/7 (3077 и 3101 pytest); выкладка не проверена.
Следующий ограниченный этап §8–10 handoff. Не новый платёжный контур,
не изменение цены, не расчёт полного CAC и не запуск провайдера.

## Зачем

Существующий Telegram publisher списывает комиссию через
`GrowthBalanceService.record_service_charge`, ключ
`telegram-execution:<action_id>`, затем пишет аналитическую проекцию
`distribution_experiment_spend`, `spend_id=uuid5(NAMESPACE_URL, charge_key)`.
Это одна и та же комиссия клиента, а не два независимых расхода.
Внутренний P7 использует другие synthetic ключи и не является
боевой квитанцией. Нет переноса legacy обязательств.

`app/project_growth_cost_reconciliation.py` получает только уже проверенные
P9b уникальные Telegram community placements отчётного интервала:
`experiment_id`, `action_id`, тип действия, timestamp подтверждения.
Оператор не может передать произвольный action; API P9b, флаг и ограничение
одним согласованным проектом сохранены. Сверка работает в той же read-only
REPEATABLE READ транзакции. Эмуляция по-прежнему FIXTURE_ONLY.
Если нет проверенной цели/ключа/connection proof, поле сверки = null.

## Источники и границы учёта

1. Сохранённое wallet booking: ровно одна строка под каноническим ключом
   проекта и действия; подтверждаем project, category, action, experiment,
   platform, положительную сумму в целых микродолларах и время
   `published_at <= booked_at <= observed_at`. Синтетические записи
   исключены. Booking после конца окна размещений включается, если уже
   наблюдаем к моменту отчёта — это та же когорта размещений.
2. Аналитическая проекция: точный UUIDv5 по исходному ключу, experiment,
   EXECUTION_FEE, OBSERVED, источник telegram_autonomous_execution,
   тот же growth_balance_charge_key, тип действия и та же сумма,
   `booked_at <= occurred_at <= observed_at`. Конфликт, отсутствие или
   дубликат не считается второй платой. Проверяем уникальность spend IDs
   по всем размещениям когорты и каноническую сохранённую запись.
3. Незакрытые legacy fee holds: связь только по точному ключу, проекту
   и типу. Это обязательство, **не** расход. Удержание, оставшееся после
   booking, не суммируется с ним; overlap и разные суммы — разрыв сверки.
4. Другие наблюдаемые analytics суммы на этих experiment:
   RESEARCH_FEE, DISTRIBUTION_SPEND, OPERATING_COST и EXECUTION_FEE без
   точного mirror. Выводятся отдельно; не складываются с booking и
   не выдаются за списание денег, внутреннюю себестоимость или все
   расходы проекта. ESTIMATE/SYNTHETIC, отрицательные/невалидные
   суммы или доли микродоллара не попадают в агрегат. Не переносим
   расходы других проектов или placements из других когорт.

Все числовые результаты в микродолларах, кроме явно обозначенного
mean fee USD. Не выгружаем booking keys, actors, native IDs, project IDs,
справочники, контент, токены, платёжные данные или сырые записи.

## Отчёт `publication_cost_reconciliation`

| Поле | Смысл |
| --- | --- |
| confirmed_placements | Количество однозначных сохранённых размещений P9b в том же окне |
| settled_fee_placements / known_settled_placement_fee_micros | Известный точно связанный booking; частичный факт, даже без mirror |
| reconciled_fee_placements / reconciled_placement_fee_micros | Booking, который совпал с проекцией. analytics_mirror_micros — **та же сумма**, не добавка |
| known_outstanding_placement_hold_micros | Связанные незакрытые удержания без booking. Не часть расходов |
| observed_other_analytics_micros | Раздельные наблюдаемые категории, не подтверждение wallet |
| unlinked_analytics_execution_fee_micros | Не связанная с booking аналитика execution fee. Требует сверки |
| fully_reconciled_placement_fee_micros / mean_reconciled_fee_per_placement_usd | Только если каждое подтверждённое размещение имеет однозначный точный booking+mirror и нет конфликтующих знаков обязательств |

`no_confirmed_placements` ≠ измеренный нулевой расход.
`reconciliation_required` при неизвестном/конфликтующем booking, mirror
или hold; доступен только доказанный частичный факт.
`placement_fee_reconciled` значит **только** сверку комиссии известных
размещений, не полный inventory, не подтверждение всех расходов,
не полный CAC и не покрытие клиента/проекта. Нигде нет свободного
бюджета, выведенного из этого неполного набора; существующее устройство
Growth Balance, launch limit и подтверждённые платежи не меняются.
`full_cost_ledger_complete=false`, actual_cac_usd=null,
planning_evidence_approved=false, execution_authorized=false.
Не предлагать новую ставку или стратегию исходя из этого отчёта.

## Приёмка

23 новых локальных теста, включая действующие Growth Balance reserve →
record → повтор → DistributionAnalytics add_spend → повтор: 1000 микродолларов
забронированы ровно один раз. Проверены поддельные, неактуальные,
двойные, частичные и чужие записи, незакрытые holds, поздняя запись,
отсутствующая аналитика, финансовая точность и неизменность источников.
Отдельный PostgreSQL-тест в полном CI проверяет единый snapshot при
параллельной записи booking и mirror. Целевой регресс с P1–P9c,
ingestion, wallet — 463 passed / 12 skipped; нужные PostgreSQL проверки
не выполнены локально. Дополнительно 65 тестов legacy Telegram
execution fee, idempotency analytics, wallet reservations и Meta budget
прошли. Ruff, frozen benchmark и каноническая схема —
без изменений. Сборка локально overlay прежних проверенных файлов,
не полная копия точного дерева CI.

## Остаток

Закрытый inventory/ingestion watermark и first-event dedup по всем
разрешённым источникам; реальные P7 квитанции, привязка к точным версиям
P2/P5 и полная финансовая экономика (тариф клиента, поиск, профиль,
LLM, прочие provider costs, точная сверка бюджетного периода/legacy).
Раздельные paid/organic адаптеры через существующие механизмы и
согласованные права. Не утверждать зрелый C или CAC по частичному факту.
Боевой пилот, включение флагов, изменение данных и внешнее исполнение
требуют отдельного согласования.
