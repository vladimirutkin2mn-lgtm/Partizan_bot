# Telegram autonomous discovery → membership → execution

Partizan customers do **not** need a "Check group" step per community.

Customer-facing setup is: choose Telegram, connect client-owned account,
enable bounded automation and optionally enable `allow_community_joins`
(the new authorization UI preselects this scope for clear opt-in). Older
automation grants default to `false` so no existing customer inherits
unconsented account mutations.

## Observed in production, 30 November 2026

The read-only check on #649 (`f5634b8f`) inspected the saved FemDom run at
16:40 MSK. The publisher checked `@findom_gospoja0` and `@poiskrabovirabin` as
standalone group-message targets; both recorded `JOIN_REQUIRED`. The account
did not join either group and the run did not produce a new draft. In that
release, automatic joining ran only during an already-approved automatic
execution, so it could not unblock the project with required manual approval.
The read-only check did not change the account or the project.

## Candidate: membership before manual review

The normal recurring worker can make an independently authorized membership
attempt before a due discovery pass. Ordinary discovery, preview, workspace
reads and one-off checks still do not join or send. This step:

1. Reads a saved, recent, natively verified public group with confirmed audience
   fit and a `JOIN_REQUIRED` check for the connected account. It requires an active
   mandate that allows Telegram and preparing standalone group messages, an AUTO
   channel using the client-owned account, manual text approval, and an ENABLED
   grant with explicit `allow_community_joins`. This is not an invite-link flow.
2. Checks the current account, group identity, known restrictions and eligibility
   again before joining. A known write ban, read-only group or explicit prohibition
   on promotion blocks the attempt. The membership-only step does not treat
   unverified promotion rules as permission to promote or enable automatic sending.
3. Uses the shared cap of three attempts per project per UTC day and one durable
   claim per project and native group. An uncertain result does not allow a blind
   repeat. After the attempt, a new publisher preflight must report `READY` to
   treat membership as settled and the target as writable.
4. Prioritizes a group that became writable in the existing bounded native
   inspection rotation. Any prepared Telegram text still needs manual approval
   of that exact text and target. The membership step does not approve or send it.

The workspace distinguishes a standalone message to a group from a reply or
channel comment. A fresh, confirmed, writable standalone target is the public
group URL itself; no post number is needed. In Activity the target may appear as
active when its saved publisher check is READY. Known blockers or old/unverified
records stay out of the active list. Display only reports saved evidence and
does not authorize or perform a send.

This is a code candidate; no merge, deployment or live membership test is
claimed. The separate search-coverage defect (enough saved communities can
suppress broader Telegram search even when no target is actionable) remains
deferred.

## Existing automatic execution workflow

1. Read-only discovery and native publisher preflight select relevant
   communities/posts.
2. When an APPROVED Telegram action executes under an enabled AUTO channel
   and active customer-owned automation authorization, preflight re-checks
   current account write access.
3. READY → publish through the unchanged governance and publisher path.
   JOIN_REQUIRED → only if `allow_community_joins` is true, validate
   immutable saved opportunity ID and target URL, native entity ID, fresh
   24-hour evidence, DIRECT-confirmed audience and a sourced community rule
   allowing participation and promotion. A community moderator's ban or
   restriction always wins.
4. At most 3 joins per project/day. Claim a durable membership-attempt key
   by project+native destination ID BEFORE contacting Telegram. No blind
   repeats after errors or process crashes. Native group IDs are rechecked.
5. After one Telegram join, run a fresh read-only post-join preflight. If
   permissions are not READY, STOP. Membership is not send authorization.
6. ONLY the already approved action passes to the existing publisher,
   telemetry, cost recording, result observation and portfolio analytics.
   Failure/uncertainty never incurs a successful-publish charge.

## Source-verification requirement (intentional fail-closed gate)

The execution path needs `community_commercial_rules` metadata:
`{"status":"VERIFIED_ALLOWED","allows_participation":true,
"allows_promotion":true,"source_url":"https://..."}`.
Audience fit or the existence of a writable UI button **cannot** prove that
promotional messages are permitted. Unverified/forbidden rules do not enable
membership recovery in the automatic publishing path. Future autonomous
community-rule extraction must supply independently verifiable source evidence
and freshness; do not hardcode `VERIFIED_ALLOWED` on every community or treat
user-provided marketing text as moderator permission.

## Tests and roll-out

- New opt-ins explicitly include self-join; old grants cannot be auto-upgraded.
- Comment under channel linked discussion, reply under a group, and standalone
  group posting support the same conditional JOIN_REQUIRED recovery.
- Discovery and manual preview do not join. The automatic publishing path
  still cannot join for an unapproved action or when promotion rules are
  unknown. Neither path bypasses a known account ban, ambiguous target,
  stale evidence, target mismatch or a failed/unknown prior join.
- The existing FemDom dogfood/manual experiment continues to require explicit
  `публикуй`; this implementation does not turn that test into autonomous mode.
- No changes to account avatars, bio, public profiles, publishing limits or
  fee schedules.

The legacy per-group membership API can remain an operator diagnostic tool;
it is not a normal customer journey. ChatGPT-connector support is orthogonal
to Partizan's autonomous execution.
