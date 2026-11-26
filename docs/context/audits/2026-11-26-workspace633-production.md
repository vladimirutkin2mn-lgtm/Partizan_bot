# PR #633 — production verification, 26.11.2026

PR #633 was explicitly approved for merge by the user (“Мержи 633”) and squashed as
`8185e38d4bbe0b5ed60a688b4c52a1f5fd79796a`.

- [PR CI](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/actions/runs/45877817809): success, 2185 Python tests and 21 DOM tests.
- [Main CI](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/actions/runs/45880994384): success.
- [Production deploy](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/actions/runs/45882415237), job 140124732360: success. Logs verify /version and public release identity as 8185e38; API, paid-control-worker and autonomous-growth-worker all report that release with Telegram v18 enabled.
- The deploy's release verification completed at 19:19 UTC (22:19 Moscow).
- Authenticated UI inspected at 2026-11-26T19:20:38.152Z.

## Observed UI

Home shows the actual ATMOSPHERE community and saved text. **Review comment** is enabled.
Clicking it opens the exact target https://t.me/a_sfera/2148 with the saved content:

> Мне нравится идея познакомиться за чаем. И первой заговорить я бы тоже не постеснялась

The modal shows Use my account, the approval/send confirmation checkbox and
**Approve & publish comment**. The checkbox is enabled and **unchecked**; the final
button is visible and disabled until confirmation. The text and controls fit the
desktop viewport and are readable.

Screenshots: [Home](2026-11-26-workspace633-production/home.jpg),
[draft and confirmation](2026-11-26-workspace633-production/draft.jpg).
[Observed checks](2026-11-26-workspace633-production/checks.json).

## Boundaries

This inspection only reloaded Home and opened the preview. The checkbox was not
changed and the publish button was not clicked. No approval, send, join, pause,
channel preference or automation change was initiated by the inspection.

D09 and the Home-to-preview entry point are verified on the deployed UI. Actual
approval/publication and a Telegram receipt are still awaiting the user's explicit
per-item send decision. U04–U06/U08 and the remaining diagnostic copy from the prior
walkthrough are not declared fixed by this verification.
