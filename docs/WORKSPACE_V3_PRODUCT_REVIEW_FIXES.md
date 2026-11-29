# Workspace v3 — product review fixes, 29 November 2026

## Evidence and scope

PR #643 was merged as `67ad3751685b1058c0af9b2a1d4f8bfc6cf59d9f`.
Main CI 46203740337 and production deployment 46205036294 succeeded; public
release identity and browser assets were verified by the deployment smoke.
The owner's subsequent authenticated desktop walkthrough found substantive gaps.
The earlier candidate documentation describes preparation, not today's release state.

Confirmed on that release: Results showed two Telegram publications but only an
OTHER/zero channel row; the Activity/Activity tab returned to Results; closing
publication → channel → balance details unwound every overlay separately. Strategy
opened a long registry and research report with generic scored audience segments.
The legacy product card exposed setup metadata and many empty fields next to an
already prepared clarification. Sources, versions and profile assets were absent
for the old project; absence must not be filled from current mutable facts.
The main learning summary incorrectly counted preview channel directions as
audience hypotheses. Activity used browser-local time while publication details
used UTC and Telegram scheduling used Moscow time.

No live publication, pause, channel change, product save, source refresh or payment
was performed in that walkthrough or in preparing these fixes. This document
contains no customer account, session, private invitation or raw production data.

## Implementation

- Resolve an owned experiment's channel from its linked action. The native
  DistributionExperimentView schema has no platform field. Use the same resolver
  for payments, event summaries, period costs and channel rows. Check the reverse
  action/experiment relationship; retain an explicit legacy platform or OTHER
  when identity is unknown. Include confirmed publication channels in the table.
- Keep internal native tab clicks from changing the hash to Results. Activity
  progress/history and Strategy research/tests retain their own routes, including
  Browser Back. Native controls remain the single mutation path.
- Close dismisses the whole details view and returns to its originating section.
  A separate Back action traverses nested details.
- Strategy begins with saved product/audience evidence, current assigned voice,
  historical preparation basis where present, recorded decisions and unknowns.
  Proposed product evidence is labelled as awaiting review. Registry and research
  diagnostics remain accessible in collapsed archives. No active strategy, voice,
  model assessment or customer improvement is invented to populate the screen.
- Count actual saved audience hypotheses, not channel directions, on Home.
- Separate saved product facts from a pending clarification; opening a product
  no longer opens its editing form automatically. Explicit Review opens the
  existing proposal without another analysis. Initial setup's Review product CTA
  still opens it in one action. Legacy setup metadata is replaced in presentation
  by the owner's current description, with an explicit review warning; stored
  facts and revisions are not changed. Compact missing fields and explain how
  future versions will become available.
- Fold undated historical actions, retain their native controls and filters,
  and hide empty date groups. Use Moscow time for publication/history/community
  instants. Reporting date buckets remain explicitly UTC; changing accounting day
  semantics is outside this patch.
- Show last completed search and last confirmed publication together. A completed
  search is not presented as a publication. An unavailable publication outcome
  stays unavailable rather than acquiring a fabricated blocking reason.
- Replay the scoped workspace snapshot for adapters loaded after a fast response.
  The replay uses existing data rather than fetching the workspace again. Clear
  snapshots on refresh/sign-out; product evidence is scoped to the selected card.
- Fit all five primary tabs at 320px without a separate horizontal nav scrollbar.

## Verification

Synthetic browser QA used the actual FastAPI-rendered HTML and current app assets,
with native-shape experiment records (no platform), recorded costs and confirmed
actions. All non-GET writes were rejected by the preview transport. Desktop Results
showed the same Telegram count/spend as its details; Strategy showed the new summary
and collapsed evidence. Activity progress stayed on its route. At 320/390px the
main page, Results and Strategy had no document-level horizontal overflow; the final
320px navigation fit all five tabs. The publication → channel → balance chain
closed with one click on 320px. These are isolated preview observations, not proof
that the follow-up has been deployed or that all production data has been migrated.

Targeted Python and DOM scenarios include native-schema channel attribution,
incompatible action links, the actual nested tab event path, single-click dismissal,
saved evidence/XSS, pending-versus-confirmed product state and delayed adapter load.
Exact final test counts and candidate CI are recorded in the follow-up PR.

## Remaining data and pipeline limits

Zero recorded growth-balance charges is not proof of zero underlying provider cost.
The old project's balance displayed a completed top-up and no recorded charges;
this UI patch does not backfill charges or change billing. A provider/charge-ledger
reconciliation remains a separate investigation. Likewise, the current search status
does not contain a complete publication-decision trace. Exposing the last search
and publication is not a claim that their causal link has been established.

Missing historical snapshots, original submissions and profile assets stay unknown.
P04 generation/apply/publication integration, automatic strategy reassessment and
live tracking coverage are not closed by these presentation fixes. No migration,
LLM call, profile installation or publication is triggered by reading Strategy.
Merge/deployment of this follow-up requires a new explicit owner «мержи».
