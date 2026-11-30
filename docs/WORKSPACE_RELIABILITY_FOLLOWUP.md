# Workspace reliability and customer explanations — 30 November 2026

## Agreed scope

The owner approved five fixes following a joint authenticated walkthrough: initial
channel loading, consistent spending and balance precision, an actionable publishing
status, returning from profile assets to Telegram settings, and readable placement
explanations. Product understanding, audience segments, voice, profile generation and
installation, acquisition instrumentation and the full onboarding/publishing chain
are explicitly deferred to a new project. This patch changes no publishing permission,
mandate limit, selection algorithm, pricing policy or production customer facts.

## Verified baseline

PR #645 is merged as `f0f1ea5b3cb79902873fb6c9aa5088a7d871f16f`.
Main CI 46307976833 and production deployment 46309368409 succeeded.
The subsequent owner-session walkthrough on 30 November showed three confirmed
publications in two communities, including a new receipt dated 29 November at
23:59 MSK. These are confirmed delivery records, not measured customer acquisition.
The walkthrough did not independently recount RUNNING slots or recheck remote
Telegram messages/profile availability.

Results and spending history displayed a settled $0.001 charge. The older Activity
cost block displayed zero, and rounding made the balance equation appear inconsistent.
The first workspace opening timed out while loading channel controls; one reload
recovered. Nineteen undated actions were correctly folded, publication/channel/balance
navigation worked, but closing profile assets returned to Overview. The current search
was scheduled separately from the last completed search; no later channel-specific
publishing decision was shown. Telegram settings retained a one-publish-per-rolling-
24-hours limit. No setting, permission, account profile, publication or join was
changed during review. No raw customer identifiers or report dumps are committed.

## Candidate behavior

- The workspace renders its core results before channel controls finish. Channels
  remain explicitly loading/unavailable, with one bounded timed-out-GET retry and
  a read-only recovery button. A failed refresh removes old editable channel controls;
  a fresh successful read restores them. A late response cannot populate a different project.
  Response-body reads share the timeout. Known workspace/channel snapshots are
  reused by the bootstrap adapters; presentation-only DOM changes do not trigger
  repeated settings reads. Each channel request calculates product analytics once,
  rather than independently rebuilding it for channel metrics and balance readiness.
  This removes observed duplicate work; production latency still needs verification
  after deployment and is not inferred from an isolated preview.
- The v3 Activity spending block uses the same canonical Growth Balance snapshot as
  Home/Results spending history, explicitly labeled all-time. Unavailable figures
  remain unknown. Action history reads an independently settled, project/action/
  experiment-scoped Telegram execution charge even after its play is replaced.
  Unknown action fees are not rendered as zero or as the total cost of a comment.
  Existing ledger entries are read; no charge is backfilled, duplicated or invented.
  Amounts retain micro-dollar precision, including available balance and the equation.
- A separate publishing-availability projection reads the current saved settings and
  project publish guard. It shows the rolling-window limit and earliest eligible
  next check, independently of the search schedule and last worker outcome. It
  does not promise a send or perform a new permission/provider check. Missing or
  future guard evidence is unknown; pause/off/setup take precedence. When a displayed
  window expires, the UI requests a new check instead of retaining a past future time.
- Detail-route matching uses route boundaries. `channels` is no longer confused with
  the singular `channel` evidence route, so Close/Escape returns profile viewers to
  their originating Telegram settings. Direct detail links retain the safe default.
- New preparation snapshots retain the audience decision already present in the
  selected opportunity. Customer wording uses that captured evidence; historical
  records are not rewritten from today's registry. Existing readable reasons stay
  intact. Old diagnostic score strings receive an explicit missing-explanation state,
  rather than an invented positive audience verdict. The customer research view
  similarly separates readable rationale from internal heuristic scores. The writer
  v18.6 prompt and selection/approval behavior are unchanged.

## Verification and rollout

Synthetic regression tests cover cold/failed channel loading, bounded retries,
project changes, profile close/Escape, fractional reconciliation, retained charge
ownership, limit boundaries and expiry, and immutable placement evidence. Preview
and visual CI use synthetic data and intercepted transport. Exact final checks,
candidate SHA and full PostgreSQL/build CI are recorded in the PR.

Local validation: 195 targeted Python checks and 88 DOM interaction checks pass;
Ruff, all browser JavaScript syntax checks, the frozen 10-post/30-variant benchmark
and byte-for-byte pipeline diagram parity pass. Manual browser review used the
actual application assets with synthetic intercepted reads at desktop and 320/390px:
no horizontal overflow, exact $9.999 balance, separate search/limit/check messages,
and profile Close returning to Telegram settings. Late adapter initialization is
covered separately so a fast core response cannot lose the saved project status.
Visual CI adds seven scenarios to the existing 46, including these regressions.

The optional `tools/reproduce_pipeline_handoffs.py` harness stops at
`PRODUCT_DEPENDENCY_STALE` during its cached ICP read. The identical failure was
reproduced on the unchanged baseline tree `ddf68a75d6d4037f787cedc43d5c22435a5d130e`;
it is not a successful full-chain acceptance run. The deferred full-chain work
includes updating this historical harness to the current product-revision contract.

This candidate is not merged/deployed. A new explicit owner «мержи» is required.
After deployment, verify a cold authenticated opening, the same costs in each view,
the displayed rolling limit and return navigation. A complete onboarding-to-result
acceptance run remains deferred to a new project, as requested by the owner.
