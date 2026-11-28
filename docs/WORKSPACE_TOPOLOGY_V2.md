# Workspace v2 — first implementation slice, 28 November 2026

Approved target: Overview / Results / Activity / Strategy / Channels, plus the
project card with Product / Sources / History and immutable historical evidence.
The reviewed standalone HTML is design evidence, not production logic or data.

This PR implements the first slice on main 110bd9ca (#642):

- Five primary sections reuse the existing tab controller, data and native actions.
  Results opens performance; Activity opens saved history with current work available;
  Strategy groups research and tests. Channels and Overview retain their live behavior.
- About <actual project name> opens the native product card without a nested Project
  disclosure. Product editing and explicit source refresh retain their existing endpoints.
- Sources and History read the owner-checked product endpoint. Immutable fact snapshots
  are projected through the semantic fact whitelist, scoped to the owned product.
  Before/after comparisons use the previous recorded snapshot, never a fabricated vN.
  Unrecorded authors and reasons are labelled unknown.
- Existing project briefs are mutable. The earliest saved old intake may be displayed,
  but it is never relabelled as an immutable original submission. Original capture for
  new projects, complete source snapshots and persisted edit reasons remain required.
- Global pause notice mirrors the existing PAUSED state and invokes the same explicit
  Resume button; no permissions, channel activation or publishing paths change.

Still outstanding for the full approved design: dedicated channel-performance and
publication drill-down; immutable action-to-strategy/product provenance; automatic
strategy reassessment with persisted evidence; true initial source capture and change
reasons; final visual parity and touch chart inspection. Do not port the prototype's
local timer, sample budgets, per-channel limits or illustrative results into production.
No new publication provenance is inferred for older actions.

Validation: 56 DOM scenarios and 13 product revision tests passed before final cleanup;
new scenarios exercise navigation, real snapshot rendering, XSS-safe source text,
owner isolation and read-only history. Existing exact review/publish and channel
management tests remain in that suite. No live Telegram/model calls. Full CI and final
post-cleanup results are recorded in the PR; no production visual QA or deployment
has been performed. This is a reviewable first slice, not completion of the redesign.

PR #643 is a draft. Local full-suite database tests require PostgreSQL, unavailable
in this executor; CI runs those tests with a PostgreSQL service. The first CI run is
[46166688586](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/actions/runs/46166688586),
source a4f2a4e; final navigation selection cleanup requires a new run.

Visual CI 46166967537 on 4094894b passed 43 frames, no overflow or page errors;
only the established synthetic publish scenario mutated. Sources at 320px was
inspected; its repeated budget/project metadata is removed in the final cleanup
so source text is available immediately below its tabs. Final CI remains pending.
