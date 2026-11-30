# Telegram: customer review and publisher access

## Owner decision and verified incident — 30 November 2026

The owner requires manual approval of each Telegram comment during the current
project phase. AUTO channel selection and a saved transport authorization must not
delegate approval of an individual draft. Automatic sending was paused through the
customer Telegram settings after explicit owner confirmation; the UI confirmed
`Paused`. This patch does not resume it, join a community or send a message.

Read-only diagnostic run [46408403821](https://github.com/vladimirutkin2mn-lgtm/Partizan_bot/actions/runs/46408403821)
on deployed `84d2129` established that the recorded comment under `a_sfera/2151`
was sent on 29 November at 23:59:22 MSK, with a native Telegram message ID and an
immediate PRESENT observation. A worker decision used mandate version 7 with
`autonomous_approve=true`; the project had an older ENABLED automation grant.
This is a worker approval, not evidence of a human approving the exact comment.
The send predates #646. Later access loss does not disprove that historical send,
and the saved observation does not establish that the message still exists today.

The 30 November 10:30 MSK discovery check had already made the specific live card
STALE after `ChannelPrivateError`, but there was no durable restriction for that
community. Audience confirmation remained in the registry. The owner's screenshot
shows an administrator ban; the generic saved error alone cannot establish when a
ban occurred or distinguish every cause of unavailable access. The diagnostic made
zero provider/model/search/publish calls and zero database writes. Raw reports,
customer UUIDs, sessions and comment bodies are not committed.

## Candidate behavior

### Review is independent of channel mode

- A customer project's `telegram_review_policy` defaults to `REQUIRE_APPROVAL`,
  including legacy or invalid values. A future explicit `AUTOMATIC` policy is
  separate; this patch adds no customer opt-in endpoint or automatic-policy UI.
- Telegram-only mandate reconciliation retains manual approval. A mixed mandate
  can retain its existing Meta approval behavior, while Telegram has an independent
  review gate. Operator-only mandates retain their existing explicit semantics.
- The worker may prepare an eligible draft, then records WAITING_APPROVAL. Saved
  AUTO/ENABLED or an old APPROVED action cannot bypass the review policy through
  automatic execution, membership recovery or the automatic publishing endpoint.
- The existing customer send endpoint still requires confirmation of the exact
  target and text, with explicit approval when the action is PREPARED. Preparing,
  approving one draft or resuming the transport grant does not opt into automatic
  approval of later drafts. Policy and grant are displayed separately in settings.
- Activity describes review as required rather than promising a future automatic
  send when a rolling limit expires. Search timing remains separate.

### Write access precedes expensive post work

- Known restrictions are checked before recurring native post reads. The connected
  publishing account is checked before post assessment/composition; retained READY
  plays receive a fresh target check before the writer is called.
- A confirmed write denial is retained for the publisher account and community,
  independently of audience fit. Same-account reconnects do not erase it; a
  provably different account does not inherit a scoped denial. Legacy unscoped
  restrictions remain unavailable pending review rather than being silently cleared.
- A temporary failure or `ChannelPrivateError` is not labeled a permanent ban.
  Unknown access and JOIN_REQUIRED defer drafting; they do not authorize joining.
  Generic discovery of new candidate handles may still use its normal search
  budget: this patch does not promise that all source discovery is free of LLMs.
- Existing final send-time checks remain. A saved positive access observation is
  historical evidence, never a current sending permission. The manual-review gate
  also remains independent of write access and of saved transport authorization.
- Customer community cards retain the audience assessment and separately show
  blocked, unknown, join-needed or stale access. A blocked or unverified restriction
  cannot appear as an active publication target. Customer reads do not probe
  Telegram, seed restriction records or mutate saved cards.
- A write-blocked community does not count toward usable native opportunity
  coverage or suppress discovery of alternatives. Its audience evidence remains
  available in the registry. The Strategy disclosure reveals the saved cards even
  when their response arrives after the route adapter has moved the panel.

## Verification and rollout

Regression coverage uses synthetic stores, fake providers and composer counters:
legacy grants, repeated reconciliation, mixed-channel mandates, already-approved
actions, manual exact-content sends, account changes, known bans, transient errors,
retained READY plays, no writer call before successful access, and read-only UI
projections. The v18.6 prompt and frozen human benchmark remain unchanged.
Exact checks and candidate SHA are recorded in the PR. This is a candidate, not a
claim of production rollout or a complete onboarding-to-acquisition acceptance run.
The latter remains deferred to a new project. The existing optional historical
handoff harness has a baseline stale-ICP dependency failure, as documented in #646.

Merge requires a new explicit owner «мержи». After deployment, verify the saved
pause, manual-policy wording, WAITING_APPROVAL, and blocked-community presentation
without resuming automation or posting. An operation already in flight before a
pause may complete; a pause is not claimed as remote cancellation.
