# U05 — synthetic visual evidence, 27 November 2026

PR: [#637](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/pull/637).
Source: `67e98694692fb3134999a5bb863962eed8d9be6a`.
Run: [45993857503](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/actions/runs/45993857503),
job `workspace-visual`, success. Reproduce: `python -m tools.render_workspace_review`.
The same run's `test` job passed 2191 Python tests, DOM interactions, lint, runtime
configuration checks and the production image build. This evidence commit changes
only documentation and the three stored PNGs; it does not alter that tested source.

All requests are intercepted with synthetic fixtures. These are conditional UI
examples, not observed production data or a production freshness statement.
No real Telegram calls, searches, joins or publications occurred.

The run produced 12 screenshots, including the prior Home/review/history scenarios.
Browser result: `mobile_overflow=false`, `mock_publishes=1` (existing review smoke
scenario only), `other_mutations=0`, `page_errors=[]`.

The three U05 frames below were inspected at desktop and 390×844 mobile viewport.
Confirmed audience remains separate from post freshness; Excluded is a separate
local tab, and the old saved post has an explicit freshness warning. No overlap,
clipped text or horizontal overflow was observed.

## Saved communities

![Saved communities](10-telegram-saved.png)

## Excluded

![Excluded community](11-telegram-excluded.png)

## Mobile

![Saved communities on mobile](12-telegram-mobile.png)
