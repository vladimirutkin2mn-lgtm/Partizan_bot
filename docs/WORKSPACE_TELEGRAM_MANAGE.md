# U08: выбранный Telegram вместо общей таблицы — 28 ноября 2026

Макет согласован пользователем: Manage открывает Telegram, фактический статус,
аккаунт, режим AUTO / RESEARCH_ONLY / OFF с Save changes; разрешения и лимиты
свёрнуты. Реализация подготовлена к ревью, не merged/deployed.
База main `70813176` (#641), исходное дерево совпало с GitHub
`8c58abe6b3b8ff78a9be514c7d206fe6c3554060`.

## Поведение

- Manage и прежние Set up / Reconnect / Choose execution mode для Telegram
  показывают только выбранный канал. All channels возвращает список и отбрасывает
  несохранённый выбор. Другие каналы сохраняют прежние пути управления.
- Общая пауза имеет приоритет. Разрешение публикации не выдаётся за работающую
  автоматизацию. OFF, research-only, manual publisher, потеря подключения,
  backend execution blocker и неизвестное состояние различаются.
- Аккаунт берётся из существующего connection DTO: display_name/username,
  ACTIVE, disconnected или ошибка чтения. Имена экранируются. Ошибка чтения
  не превращается в утверждение «не подключён» и новый login/enable prompt.
- Mode radio меняет только локальный draft. Save отправляет прежний channels
  PUT с единственным `{platform: TELEGRAM, mode}`. Не отправляет publisher_mode,
  лимиты или разрешения. Backend остаётся источником допуска AUTO и ошибок.
  Во время Save повторный submit заблокирован; ошибка показана рядом с выбором,
  сохранённый badge не меняется оптимистически. Обновление серверного режима
  во время редактирования блокирует сохранение устаревшего выбора.
- Publisher selector, phone/code/2FA, disconnect и bounded automation permission
  используют прежние DOM data-атрибуты, handlers и endpoints. Разрешения не
  включаются при открытии/сохранении режима. Требуемые native confirmations,
  включая отдельное согласие на автоматические публикации, сохранены.
- Account connection и Publishing & limits по умолчанию свёрнуты. Read-only
  статус не подменяет разрешение или лимиты. Действующий backend может требовать
  дополнительную настройку до AUTO; UI не обходит это условие.

## Чтения и границы

Backend, scheduler, worker, writer v18.6, governance и лимиты не меняются.
Проекция фактического статуса использует текущий workspace autopilot + channel
DTO, а имя аккаунта/permission — существующие read endpoints. Не утверждает,
что включённый канал означает прямо сейчас выполняющуюся отправку.

Channel refresh атомарно принимает локальный набор connection states только
для текущего project id и последнего поколения чтения. Смена проекта/выход
сразу очищает аккаунт, challenge, режим и несохранённые поля. Старые read или
login ответы не восстанавливают данные после смены контекста. Ошибка чтения
настроек не оставляет редактируемую старую форму. Существующее уведомление
об изменении workspace после PUT/успешного login сохраняется без второго
контроллера мутаций. Стабильный overview DOM сохраняет Manage/focus при локальном
редактировании; core rerender распознаётся и адаптируется заново.

Открытие/возврат не вызывает LLM, discovery, join, approve или publish. В этой
работе реальный аккаунт, режим канала и разрешения не менялись.

## Проверки

- 54 DOM-сценария: прежние exact review/publish/receipt flows плюс selected
  Manage, read-only navigation, local draft/back, одиночный PUT, save rejection,
  connection/permission read failure, поздний ответ после смены проекта, поздний Save
  после повторного входа и
  штатные phone/code/PASSWORD_REQUIRED/ACTIVE. Transport полностью synthetic;
  mock Response.clone поддерживает прежний native mutation observer.
- 20 целевых Python-проверок channel UI/backend/Telegram AUTO/cache прошли.
- Visual QA: `python -m tools.render_workspace_review`, 39 синтетических кадров:
  новый Manage, draft, limits, 390/320, disconnected и read failure; прежние
  Home/Results/history/review сохранены. Единственная отправка — прежний mock.
- Ruff/JS syntax/diff check; канонические README/PIPELINE блоки не меняются.
  Полный CI и осмотр кадров фиксируются в PR после выполнения.

До мержа и отдельной production-проверки U08 не объявляется исправленным на бою.
Research/U09–U10 остаются отдельно. Мерж требует явного «мержи» для этого PR.
