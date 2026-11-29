# Telegram execution lifecycle and Workspace follow-up — 29 November 2026

## Verified release and read-only diagnosis

PR #644 is merged and deployed as `280ff2d9e95d9c0da7ecdaff46f1c342b616bc60`.
Main CI 46277503517 and deployment 46278787609 succeeded; public version and
browser assets were verified by the deployment smoke. The subsequent authenticated
walkthrough confirmed channel attribution, Activity routing and one-click detail
closure. It also found unresolved execution state, raw operational errors in
Strategy, unsorted legacy work and a first-open timeout that recovered on retry.

[Read-only diagnostic 46285590332](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/actions/runs/46285590332)
collected the current release at 19:43 MSK. The repository visibility was verified
private before dispatch; the restricted report expires after three days. Only
sanitized findings and synthetic regression cases are committed here. Collection
reported zero provider/LLM/search/publish calls, database writes and restarts.
Both workers were healthy; collection reported no failures.

The saved last discovery completed at 16:23 MSK: eight opportunities, thirteen
plays, four READY plays; Telegram preflight recorded one READY, two JOIN_REQUIRED
and one excluded result. These are saved checks, not fresh Telegram availability.
The latest autonomous cycles, including 19:42 MSK, stopped before preparing a new
action because the limit of two concurrent RUNNING experiments was reached.
Exactly two experiments were RUNNING, both linked to already published Telegram
comments. Both referenced plays absent from the current discovery generation.
Growth control repeatedly failed trying to evaluate those replaced plays, leaving
both delivery slots occupied. The saved mandate was ACTIVE, version 7, with a
concurrency cap of two. This establishes the observed pre-generation blocker;
it does not assert that every subsequent publishing check will pass.

## Candidate behavior

- Growth control closes a Telegram COMMENT / REPLY / STANDALONE_POST delivery only
  when the action is EXECUTED, its experiment/action/opportunity links agree, and
  a matching EXECUTED native receipt has a valid past publication time. It records
  DELIVERY_COMPLETE / FINISHED before evaluating a mutable discovery play.
  This releases a completed delivery slot and does not establish acquisition
  success. Later attributed events remain ingestible for FINISHED experiments.
- Unconfirmed, missing, future or mismatched receipts do not free capacity. Paid
  campaign control and its provider-pause/reconciliation checks are unchanged.
  The concurrency setting, daily publication cap, approvals, joins and mandate
  checks remain in force. No live state is repaired from this development session.
- A separate execution projection reads the most recent owned Telegram worker
  decision after the latest completed discovery. It exposes a dated check result
  and a bounded customer explanation, without provider exception text or UUIDs.
  A worker EXECUTED outcome alone is insufficient to show a confirmed publication:
  the owned experiment, action and native receipt must agree. Absent/old/future
  evidence remains unknown. Search schedule and execution outcome stay separate;
  temporal ordering is not fabricated into a shared search/publish run identifier.
  The latest publishing check remains visible even when the latest search failed.
- Customer wording separates technical operational failures from learning decisions.
  Raw audits remain available to operators. Strategy shows retained learning
  decisions; it does not present a BLOCK or an exception as a marketing strategy.
- Saved actions/reviews are folded in Activity, with a Saved label rather than
  Working derived from an enabled mandate. Current search status remains above.
  Undated records use the same effective timestamp as their native card/group;
  a failed attempt's execution timestamp must not prevent the undated archive from
  folding. The native review controls and retained records are preserved.
- Initial workspace opening retries one timed-out GET once, visibly announcing it.
  Repeated timeout exits to the existing recovery screen; 401/403/503 are not
  automatically retried. Other mutations are not retried. The underlying cause of
  the single observed first-open delay is not established by this recovery change.

## Validation and limits

Regression scenarios cover replaced discovery plans, all three one-shot message
kinds, release of two saturated slots without changing the cap, uncertain receipts,
late analytics, the preserved duplicate-comment/reply guard after delivery finishes,
new-post eligibility, scope/time filtering, confirmed-publication evidence and read-only
status projections. DOM scenarios exercise undated failed attempts, separate
search/execution status, folded saved work, Strategy error filtering and bounded
boot recovery. Exact final local counts and full PostgreSQL CI are recorded in the PR.
Manual browser QA used actual rendered app HTML/assets with synthetic transport
rejecting all writes. Desktop showed a separate dated publishing check and folded
saved work. At 320/390px the undated archive opened and the status remained readable;
page scroll widths matched client widths (305/375px after scrollbar). This is
isolated preview evidence, not a production rollout.

The visual CI fixture now explicitly exercises the v3 acquisition schema; the
older visual examples alone did not cover these v3 branches.

The candidate is not merged or deployed. A new explicit owner «мержи» is required.
After deployment, read a new saved diagnostic to verify that the two completed
message deliveries have closed and identify the next real check result. Do not
claim a new publication until an actual receipt exists. No publication or join
was triggered in preparing the candidate.

Historical per-experiment analytics still require a retained play for their strict
endpoint. This patch does not reconstruct deleted plans or invent historical
strategy; late events and owner-scoped performance projections remain available.
Automatic strategy reassessment, current product confirmation and P04 profile
creation/apply are separate work. The workspace showed a top-up and no settled
charges; the diagnostic does not include a provider-cost/charge-ledger reconciliation.
No missing customer charge is invented or backfilled and no pricing policy changes.
