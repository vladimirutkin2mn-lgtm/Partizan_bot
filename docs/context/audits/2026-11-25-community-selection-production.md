# Проверка сохранённого пула на production — 25.11.2026

Проверено **25.11.2026 22:54:56–22:56:04 МСК**, релиз
`f439aafccd3d75a5789f706f717b6094f411699a` после #628.
[Успешный запуск](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/actions/runs/45689794478),
job `139471906333`.
[Источник диагностического запуска](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/blob/340a1b7515c7425c163842ae463ff48fd07648ed/tools/audit_live_community_selection.py)
сохранён в истории ветки аудита; диагностическая замена workflow не предлагается к merge.

## Что действительно выполнено

Штатный `refresh_registered` развёрнутого адаптера обработал сохранённый пул:
27 записей, 12 ICP. Это **боевые чтения Telegram, обращения к модели и записи
решений в реестр**, а не read-only отчёт или офлайн replay.
Новый поиск сообществ запрещён обёрткой; публикаций, вступлений и изменений профиля — 0.
Настройки канала и mandate до/после совпадают. Их фактические значения этот отчёт
не экспортирует; равенство не доказывает активацию Telegram.

API, autonomous-growth-worker и paid-control-worker независимо сообщили релиз
`f439aafccd3d75a5789f706f717b6094f411699a`,
`telegram_audience_semantic_enabled=true`, модель `gpt-6-luna`.
Изменений writer v18.6 не было.

## Проверка повторного использования

- Все 8 прежних CONFIRMED сохранены и прочитаны через `inspect_latest_known`
  (один последний логический пост); для них нет `inspect_known` и вообще нет
  вызовов semantic evaluate, включая проверку кеша.
- `cryptojobslist_community` и `dtcgroupchannel` получили scoped REJECTED
  на фактической версии продукта/ЦА. Ни чтений Telegram, ни semantic evaluate для них нет.
- Прочитаны 25 уникальных handles: 8 CONFIRMED и 17 первоначальных UNKNOWN.
  Все native inspections вернули VERIFIED. Некоторые handles повторно прочитаны
  из-за курсора пакетного refresh; 25 — уникальные сообщества, не число RPC.
- Получены 10 успешных новых оценок: 9 UNRELATED → REJECTED,
  1 ADJACENT (@openjio) → UNKNOWN без достаточного основания для окончательного решения.
- Ещё 2 обращения вернули PROVIDER_ERROR: @poiskfanfikov и @znakomstvachannel.
  Причина исключения текущим evaluator не возвращается: timeout, отказ API,
  ошибка structured output и прочие варианты по этому отчёту неразличимы.
- Суточные резервы вызовов выросли с 0 до 12; последующие 7 попыток оценки
  вернули DAILY_CALL_CAP без новых вызовов провайдера. Это не стоимость в долларах
  и не доказательство точного количества HTTP retries SDK.
- Итого: **8 CONFIRMED / 11 REJECTED / 8 UNKNOWN**.
  UNKNOWN: семь без успешной оценки в рамках лимита (в том числе два с ошибками)
  и @openjio с неокончательным ADJACENT. UNKNOWN не исключаются навсегда.

Новая оценка модели не является оценкой владельца или независимым измерением
точности. Старый [офлайн replay 8/2/17](2026-11-25-community-audience-decisions.md)
остаётся историческим результатом и не переписывается.

## Свежие цели и доступ

Проверены штатным publisher preflight, без отправки и без вступления.

| Сообщество / цель | Результат | Значение |
|---|---|---|
| [@a_sfera /2147](https://t.me/a_sfera/2147) | READY | Комментарий доступен |
| [@bizarreclubmsk /8707](https://t.me/bizarreclubmsk/8707) | READY | Комментарий доступен под новым постом |
| @play_hard_community /431 | NO_DISCUSSION | У выбранного поста нет ветки обсуждения |
| @findom_gospoja0 | JOIN_REQUIRED | Для самостоятельного сообщения требуется вступление |
| @poiskrabovirabin | JOIN_REQUIRED | Для самостоятельного сообщения требуется вступление |

У @bizarre_afisha, @fem_tut и @moscowellebdsm1 в свежих metadata нет action target,
поэтому publisher preflight по ним этим запуском не выполнен. Нельзя приписывать
им READY или новую точную причину запрета только по отсутствию цели.
Семантическая пригодность и возможность публикации — независимые состояния.
READY не доказывает создание нового черновика или прохождение autonomous sweep.

## Все решения после запуска

| Сообщество | Решение | Основание |
|---|---|---|
| @a_sfera | CONFIRMED | Сохранённое ручное подтверждение |
| @altamino | REJECTED | Новая смысловая оценка: UNRELATED |
| @alxethiopiaofficial | REJECTED | Новая смысловая оценка: UNRELATED |
| @bizarre_afisha | CONFIRMED | Сохранённое ручное подтверждение |
| @bizarreclubmsk | CONFIRMED | Сохранённое ручное подтверждение |
| @cryptojobslist_community | REJECTED | Точечная коррекция Web3 hiring |
| @dtcgroupchannel | REJECTED | Точечная коррекция Web3 accelerator |
| @educationusa_tashkent | REJECTED | Новая смысловая оценка: UNRELATED |
| @fem_tut | CONFIRMED | Сохранённое ручное подтверждение |
| @findom_gospoja0 | CONFIRMED | Сохранённое ручное подтверждение |
| @freepeopleschedule | UNKNOWN | Нет окончательной смысловой оценки |
| @gdscaau | REJECTED | Новая смысловая оценка: UNRELATED |
| @innmind | REJECTED | Новая смысловая оценка: UNRELATED |
| @moscowellebdsm1 | CONFIRMED | Сохранённое ручное подтверждение |
| @openjio | UNKNOWN | ADJACENT без достаточного основания для окончательного решения |
| @play_hard_community | CONFIRMED | Сохранённое ручное подтверждение |
| @poiskfanfikov | UNKNOWN | Нет окончательной смысловой оценки |
| @poiskrabovirabin | CONFIRMED | Сохранённое ручное подтверждение |
| @popmods | REJECTED | Новая смысловая оценка: UNRELATED |
| @priyankamaamtestbook | UNKNOWN | Нет окончательной смысловой оценки |
| @satashkent | REJECTED | Новая смысловая оценка: UNRELATED |
| @stonfidex | REJECTED | Новая смысловая оценка: UNRELATED |
| @stratzy | REJECTED | Новая смысловая оценка: UNRELATED |
| @sutdvie | UNKNOWN | Не завершена смысловая оценка |
| @tginfoen | UNKNOWN | Нет окончательной смысловой оценки |
| @the_cashout | UNKNOWN | Нет окончательной смысловой оценки |
| @znakomstvachannel | UNKNOWN | Нет окончательной смысловой оценки |

## Осталось проверить

1. Причину двух PROVIDER_ERROR: текущий blanket catch скрывает тип ошибки.
   Нужна безопасная диагностика класса/кода ошибки без текста продукта, постов,
   API ключей и полного ответа провайдера.
2. Завершение оценки UNKNOWN после восстановления суточного бюджета; не обходить cap.
3. Независимую проверку качества новых отрицательных решений.
4. Создание черновика по READY-цели — отдельный этап. Перед отправкой показать
   точный текст и получить «отправляй». Этот запуск ничего не отправлял.
