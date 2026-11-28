# Workspace v3 — approved prototype implementation, 28 November 2026 UTC

The owner approved `partizan-workspace-review-v3.html` and requested implementation
in the existing PR #643. The three measurement variants and lifecycle states are
adaptive views of one application, not competing designs requiring another choice.
The approved synthetic prototype is preserved under `docs/design/`.

## Product decisions

- Partizan handles acquisition. Do not require revenue, LTV, profitability,
  product-quality analysis or a mandatory analytics integration.
- Show the closest recorded acquisition measure available. Identified first
  payments, signups and bot starts are distinct events; VISIT records are labelled
  recorded visit events, never renamed clicks, unique people or customers.
  Without acquisition records, show confirmed work and say its acquisition effect
  is unknown. Work has no customer acquisition cost.
- Keep enabled preferences separate from actual task state. The existing saved
  Telegram activity projection remains the source for progress, future schedules,
  delayed work and required reconnection. No fake activity or schedule is added.
- The primary promotion toggle means AUTO/OFF. When account/publishing prerequisites
  are missing, show setup instead of silently selecting RESEARCH_ONLY. Retain
  research-only choices in advanced settings and all existing permissions/limits.
- Keep five sections and the native product card, payment, connection, approval,
  exact-content review and publishing controllers. A read-only detail view never
  invokes those mutations.

## Implemented data and views

`customer_performance` includes owner-product-scoped acquisition summaries for
7/30 UTC days. Reuse first-payment deduplication; first signup/start deduplicates
across experiments by account. Foreign, invalid, future and explicitly synthetic
events are excluded. No actor identifiers are returned. A historical event stream
can have zero recorded events in a period, without claiming current feed health or
complete coverage. Last event time is not relabelled as a heartbeat.

Cost per result requires a complete dated reconciliation and matching measurement
and spending coverage. Unassigned or unmeasured-channel costs prevent a false
aggregate ratio. Canonical available/reserved/spent funds remain independent of
the selected reporting period. The read-only balance view shows confirmed top-ups
and dated costs; missing or truncated transaction history is explicit. Provider
management-fee allocation is identified as an allocation, not a new invoice.

The native Home and Results use the same period and acquisition summary. Results
adds touch/keyboard daily inspection, channel detail, exact publication content,
recorded original context and preserved preparation evidence. URL hash routes and
Browser Back retain the project query and reporting period. History filters only
the retained actions, with unknown dates separate from last 7/30-day filters.

Normal action preparation now records immutable product facts and the actual play
hypothesis/steps/success measure in `distribution_action_basis`. Exact content and
target fingerprints prevent assigning that snapshot to subsequently edited copy.
Historical actions without matching evidence remain unknown; no live/current
product snapshot is backfilled. This records preparation evidence, not a claim
that every historical LLM prompt can be reconstructed.

New project creation records the accepted original description and submitted links
separately from model output. Sources never turn a mutable current brief into an
original. The signed-in create-project path preserves the customer's exact brief,
without the internal asset-name/type prefix used for analysis. Saved revisions
include the authenticated owner and optional correction
reason. Old unrecorded authors/reasons stay unknown. Existing revision invalidation
marks dependent research for refresh; the UI distinguishes this from a completed
or explicitly queued strategy reassessment. No prototype timer or new paid model
call is introduced by workspace reads.

Telegram Profile & stories reads the existing owner-checked saved profile packs,
cached avatar endpoint and a new read-only list of retained stories per pack.
Applied/published states are historical records, not a claim that the remote
profile or story is still unchanged. No live observation, generation, profile apply,
approval or story publication occurs on opening the view. Late reads are discarded
after project/view changes. Missing previews and read failures remain distinct.

## Validation and release boundary

Offline targeted backend and DOM tests cover acquisition semantics, cost coverage,
input preservation, action-basis immutability and edited-content mismatch, URL/XSS,
project isolation, old unknown history, period sharing, funding/navigation reads
and native AUTO-only mutation. Existing review/publish tests remain mocked.
Final CI/visual evidence and the exact candidate commit are recorded in PR #643.

Local validation: 52 targeted backend cases and all 65 customer interaction cases
passed. Repository lint, JavaScript syntax, diff whitespace and the frozen
10-post/30-variant Telegram benchmark integrity checks passed. The full local
suite passed 2,235 cases, skipped one and failed seven database/production-readiness
cases in an environment without PostgreSQL; the PostgreSQL-backed CI remains the
release check. This is not reported as a passing full local suite.

The application itself was reviewed offline on synthetic data at desktop and in
320/390px frames, including Results, publication and balance details. Both phone
frames had no document-level horizontal overflow. The review found duplicate
project entries and excessive status detail on Home: the follow-up places product
and settings in the existing project menu, keeps five section tabs, and folds the
saved search/publication dates under Activity details. The 65 interaction cases
passed again after that change, including preserved native product navigation and
folded status details. A browser-policy denial prevented reopening the local page
for a final visual check of that compact-header follow-up; do not describe it as
visually verified. No production visual inspection was performed in this pass.

This candidate is not merged or deployed. A green CI proves the tested candidate,
not production runtime behaviour. Merge still requires the owner's explicit
`мержи` for the presented PR. No real Telegram actions, account changes, model calls
or paid searches are authorised by this UI implementation.
