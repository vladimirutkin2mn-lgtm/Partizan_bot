# Проверка #629 и одна карточка Telegram-сообщества — 26.11.2026

## Production после выкладки #629

Релиз `84ee4b18e05d44729369dea2dd53359c5f387306` выложен
26.11.2026 00:06–00:07 МСК. Main CI и Deploy production успешны; API и оба workers
сообщили этот SHA и writer v18.6, health/live и health/ready вернули 200.
[Deploy](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/actions/runs/45700892004).

[Контрольный refresh 45719396789](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/actions/runs/45719396789)
выполнен **26.11.2026 02:11:42–02:11:54 МСК** на развёрнутом #629.
Вызван обычный refresh_registered с наблюдателями чтений/оценок; код clock,
bridge и composer не подменялся. Это проход сохранённого реестра с publisher
preflight, без глобального поиска и без autonomous execution sweep.

- Реестр сохранил 8 CONFIRMED / 11 REJECTED / 8 UNKNOWN.
- Все 8 подтверждённых использовали LATEST_1, без semantic evaluate, даже cache-only.
- Суточные резервы модели до/после 12/12: новых платных оценок нет. Ошибки старого
  провайдера не повторялись, причина двух прошлых ошибок этим проходом не установлена.
- Publisher: a_sfera /2147 READY; bizarreclubmsk /8707 READY;
  play_hard_community /431 NO_DISCUSSION; findom_gospoja0 и poiskrabovirabin JOIN_REQUIRED.
- Bizarre /8707 остаётся свежей целью в audience map. Существующий Action
  `2462e64c-a887-4147-9f8b-3ff84327ece4` сохранил PREPARED и 91 символ текста.
  Нового черновика и вызова writer не было: повторно платить за ту же цель не нужно.
- Отправок, вступлений, новых поисков и изменений профиля — 0;
  channel preferences и mandate до/после совпали.

Это проверяет работу обычного native refresh/bridge на #629. Оно не доказывает
новое auto_prepare или полное автономное исполнение после выкладки.

## Причина D07

У a_sfera один Telegram entity_id **1642699396**, но две audience opportunity:
`c8def453-6c93-4be2-b3cc-e8dccff563cc` и `d2d01459-004c-4aec-8bfb-83ca41618194`.
У них разные icp_id и одинаковый canonical_key `telegram:1642699396:community`.
Ключ объединения ранее включал ICP, поэтому одна физическая площадка занимала
две карточки. Bridge требовал одну opportunity и оставлял обе старые цели /2146,
хотя native registry и publisher уже получили /2147.

## Подготовленное исправление

Одна активная карточка на подтверждённый Telegram entity_id и тип CHANNEL/GROUP.
Handle сам по себе недостаточен; POST surfaces, не подтверждённые native leads,
противоречащий entity_id и другие платформы не объединяются.

- matched_icp_ids сохраняет все портреты, merged_opportunity_ids — прежние ID.
- Уже выбранный canonical_community_id стабилен при следующих объединениях.
- Старые opportunity snapshots остаются по исходным ID и доступны через find_opportunity.
  Никаких redirect старых Action/Play/Experiment IDs, удалений и переписывания текстов.
- Меньшая active audience map фиксируется compare-and-swap с повторным чтением при
  конфликте. Исходные snapshots сохраняются до CAS; неуспешный CAS не заменяет карту.
- Обычный registered refresh объединяет только проверяемое сообщество перед sync.
  Discovery объединяет известные native community duplicates перед возвратом карты.
- Цель и доступ затем проходят прежние проверки. Решения registry об аудитории,
  лимиты LLM, каналы и mandate эта операция не меняет.

На офлайн-проекции исторического отчёта #625 от 24.11: 13 audience opportunity
превратились в 10; у a_sfera 2 → 1, оба ICP и оба исторических ID сохранены.
Это не повторный production-запуск, не изменение реестра 27 сообществ и не применение
правки на проде. Новые код и тесты подготовлены в отдельном PR; нужен явный мерж.

## Проверки и границы

Синтетические проверки покрывают объединение и чтение прежних ID, неизменность
связанных actions/experiments, устойчивый canonical ID, изоляцию продукта,
раздельные POST surfaces, конфликт native ID, свежий sync после объединения,
повтор CAS с сохранением параллельного изменения и отказ без перезаписи карты.
После merge/deploy проверить a_sfera: одна карточка, оба ICP, актуальный target,
исторические черновики доступны. До этого D07 остаётся открытым в production.
