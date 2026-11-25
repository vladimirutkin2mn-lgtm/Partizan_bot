# Передача свежей Telegram-цели в генерацию — 25.11.2026

Релиз production: `f439aafccd3d75a5789f706f717b6094f411699a`.
Предыдущий [run отбора](2026-11-25-community-selection-production.md) проверил
реестр и publisher READY, но не создание черновика.

В bounded no-send проверках [45694177543](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/actions/runs/45694177543),
[45694420287](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/actions/runs/45694420287)
и [45694660973](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/actions/runs/45694660973)
подготовка остановилась до writer и создания actions.

Срез 25.11.2026 23:24:43 МСК:

- Bizarre /8707: source_checked_at 22:55:58.845759 МСК, публикация 09:15:09 МСК,
  текст 790 символов, comments AVAILABLE, mode CHANNEL_COMMENT. В сохранённой
  opportunity цель null, причина LATEST_NATIVE_TARGET_NOT_ELIGIBLE.
- a_sfera: две audience opportunity со старой /2146, source_checked_at 24.11.
  Bridge требует одну запись и не синхронизирует неоднозначные совпадения.
- Код adapter передаёт в sync checked_at начала batch; source_checked_at native
  снимка формируется после чтения. Проверка now - checked >= 0 ошибочно отвергает
  свежие снимки, если now передан с начала batch.

В #629 изменён clock только для runtime-вызова sync. Явный now для воспроизводимых
проверок сохраняется. Будущие снимки не допускаются ослаблением проверки bridge.
Новая диагностика semantic сохраняет только категорию, этап, HTTP status, retryable,
product_id, public handle и timestamp, без exception text, body и headers.
Прошлые две причины PROVIDER_ERROR восстановить по этим изменениям нельзя.
Код ещё не merged/deployed. Дубли a_sfera остаются открытым D07.

## Завершение bounded проверки

[Run 45695509329](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/actions/runs/45695509329)
прошёл передачу цели и planner после применения свежего publisher preflight через
обычный refresh helper. Writer вернул текст, но execution.prepare остановился на
VOICE_PROVENANCE_REQUIRED: Action не создан.

[Run 45695943831](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/actions/runs/45695943831)
успешен **25.11.2026 23:32–23:33 МСК**: точная цель /8707, Action
`2462e64c-a887-4147-9f8b-3ff84327ece4`, статус PREPARED, creative_plan присутствует.
Публикаций и вступлений — 0. Настройки канала и mandate совпали до/после.
Чтение только известного Bizarre, без новой оценки аудитории и поиска сообществ.

Это контрольный запуск на старом релизе f439aafc с двумя локальными для процесса
поправками: completion clock при обычном sync и очистка model-provided полей voice
при фактически выключенном persisted voice. Файлы/настройки развёрнутого приложения
не менялись. Скрипт и временный workflow находятся только в истории ветки аудита;
это **не доказательство выкладки #629 или успешного autonomous sweep**.

В последнем запуске зафиксировано: persisted_voice_enabled=false,
model_voice_id_present=true, model_voice_hash_length=0. Очистка служебных полей
позволила обычному auto_prepare создать PREPARED. В коде ветки composer очищает
эти поля при выключенном слое, а при включённом назначает проверенные сервером id/hash.
Не ослабляется проверка provenance в execution service. Открыт повтор после deploy.

Два последовательных прохода дошли до writer: первый текст не сохранился как Action
из-за provenance, второй создал один черновик. Варианты не сравнивались и не
генерировались пачкой. Предыдущие три остановки были до writer; один дополнительный
проход остановился на planner до writer. Точный HTTP retry count и стоимость
этим отчётом не измерены. Сырые ответы провайдера и текст черновика в git не сохранены.
