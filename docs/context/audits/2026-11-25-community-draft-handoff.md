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
