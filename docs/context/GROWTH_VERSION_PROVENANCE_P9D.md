# P9d · точная версия исполнения и экономики

Кандидат 18.12.2026, поверх P9c #688 (7/7 CI, 3125 pytest;
ожидает мерж). Не переключает legacy, не активирует канал.

## Контракт нового контура

P7 при PUBLISH reserve атомарно вставляет
`profile_execution_version_provenance_v1` по project ID + action ID
в том же CAS, что operation, action ID, claim и Growth Balance hold.
Использует только уже согласованные исторические строки из guard набора,
а не параметры клиента и не текущий head после отправки.

Сохраняются идентичности исходного P2 plan + revision, P5 strategy +
revision, сегмент/его revision, product/goal revision, allocation revision,
P6 binding/generation, цена и slot, digest исходного approval/content.
Дополнительно фиксируются digest точных исторических записей плана,
стратегии, распределения и стабильной части P6 approved profile review.
Не сохраняются текст, username, referral token, native ID, raw customer IDs
или credentials. Digest защищает от несовпадения сохранённых версий,
а не утверждает независимое криптографическое свидетельство провайдера.

P5 может переиспользовать совместимую ранее рассмотренную гипотезу в
новой версии плана: provenance связывает **фактически выбранные**
план, стратегию и распределение. Смена head не меняет старую бронь.
P6 lifecycle/cleanup меняют mutable phase, owned artifacts, provider
revision, но не исходную версию рассмотрения профиля. Перед dispatch
проверяется точное совпадение новой проверки с независимой бронью;
недостающая/подменённая запись блокирует вызов синтетического адаптера,
не выдаёт новый hold. No automatic backfill.

## Использование P9a

- Сравнить inventory operations с независимо сохранёнными pin records
  за окно одной версии. Удалённая или перемещённая операция, дубли,
  отсутствие pin, подмена исторического контракта или approval вызывают
  отказ безопасным reason code; это не измеренный ноль.
- Проверить canonical action ID, terminal receipt ID, сумму внутренней
  стоимости в terminal receipt, exact customer fee booking с исходным
  action/generation и временем reconciliation. Не считать hold платой.
  PROVEN_NO_EFFECT — без customer booking, но с известной внутренней
  стоимостью. UNKNOWN остаётся неполной когортой, поздняя квитанция
  закрывает исходную операцию. Полный внутренний ledger ещё не доказан.
- Сохранённый pin и прочитанные основания включены в guard/digest P9a
  предложения. Смена головы сохраняет исторический факт, не предлагает
  ставку для нового плана. Обновление ставок только PROPOSED_ONLY в
  ephemeral store; синтетическое evidence не повышается до approved.
- `versioned_publication_operations` — количество проверенных
  бронирований PUBLISH включая pending/cancelled/no-effect, не число
  подтверждённых отправок. Отдельно существующий confirmed_placements.

## Реальный legacy источник

P9b/P9c возвращает дополнительный aggregate
`strategy_version_attribution`: verified_versioned_placements = 0 для
legacy, unassigned_confirmed_placements, unassigned_action_candidate_actors
и unassigned_reconciled_placement_fee_micros. Отсутствие подтверждённого
соединения — весь блок null; пустой источник не означает ноль клиентов.
Не читать synthetic pin как реальный bridge, даже при совпадении ID.
Не принимать поля plan/strategy в operational_metadata за proof.
Никаких предположений по дате/сумме/текущему head. Ставка по версии
и CAC остаются null; существующие known totals и blockers сохраняются.
Никакой правки исторических записей, живого доступа или публикации.

## Приёмка / остаток

20 новых offline cases: атомарность pin и hold (включая конфликт записи),
идемпотентность, no adapter call при подмене/отсутствии pin, изменения
исходных approval/plan/strategy/allocation/profile, потеря/перемещение
операции, terminal booking/receipt, исторический head, исключение
legacy metadata и synthetic ID. Расширен PostgreSQL race тест: loser
не оставляет pin, winner сохраняет pin после dispatch.
Целевой регресс P1–P9d, ingestion, wallet, legacy fees, Meta budget:
548 passed / 12 skipped локально (изолированные PostgreSQL проверки CI);
Ruff, frozen v18.6 benchmark, каноническая схема — проверены.
Локальная копия overlay, точное дерево PR проверяет полный CI.

Следом: закрытый inventory/ingestion watermark, устойчивое первое событие
между когортами и разрешёнными источниками, фактическая P7 provenance
и полная экономика (поиск, профиль, LLM, provider, тариф/период).
Реальный adapter/bridge и отдельно согласованный пилот обязательны.
Состояние synthetic P7 не доказывает готовность к реальному запуску.
