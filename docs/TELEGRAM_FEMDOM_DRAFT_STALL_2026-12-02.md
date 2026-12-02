# FemDom Telegram: why no new drafts since 24 November 2026

Read-only trace of production on release `dd8e5242` (#653), 2 December 2026
around 16:30 UTC. Every figure below was read from `runtime_snapshots` in that
session. Project `124cdd70-49b0-48b3-aee0-a037dda4bcd0`, product and Growth
Mandate `52d7e59e-5ac5-4363-b829-c93e33e48272` (ACTIVE, version 13, Telegram
only, `COMMENT`/`REPLY`/`STANDALONE_POST`).

## Short answer

The stuck APPROVED action `d5f96cf5` (experiment `042f1d4f`, a_sfera/2149) does
**not** empty the sweep portfolio. Since 30 November 07:30 UTC every Telegram
play the sweep can use is `BLOCKED`. The SKIPPED reason named a pending action
only because the code picked that text whenever any DRAFT/APPROVED experiment
existed.

Closing the stuck action is still correct housekeeping. It does not by itself
produce a new draft. A draft needs a writable target for the connected account
(see "What would unblock drafts").

## Decision timeline (`autonomous_growth_decision`, UTC)

| Period | Outcome | Count | Cause read from data |
|---|---|---|---|
| 24.11 18:03–18:23 | SKIPPED (older text) | 5 | pending review |
| 27.11 13:11–15:36 | BLOCKED | 30 | mandate changed during sweep |
| 27.11 15:39–15:44 | ERROR | 2 | 1 publish / 24 h limit; a_sfera/2148 was published 26.11 21:49 |
| 27.11 15:49–19:07 | SKIPPED | 41 | APPROVED `8429feb3` and DRAFT `e623900d` held the only READY opportunities of the 13:10 discovery run |
| 27.11 19:12–29.11 20:58 | BLOCKED | 600 | two RUNNING slots full |
| 29.11 20:59 | EXECUTED | 1 | a_sfera/2151 |
| 29.11 21:04–30.11 07:25 | ERROR | 125 | duplicate-target guard: plays `8dd1d08f` (53) and `2500faff` (72) still pointed at a_sfera/2151, already EXECUTED |
| 30.11 07:30–02.12 16:32 | SKIPPED | 659 | no READY play at all (below) |

## Why the portfolio is empty since 30.11 07:30

1. **Opportunity and play IDs are new on every discovery run** (about every
   6 hours). a_sfera alone has a new opportunity ID per run (`9f0a04cf`,
   `50307e40`, … `e1d6dbc2`). The pending set `{59569226, 74d2f25f,
   e623900d, 8429feb3}` never intersects the current plays, so the pending
   exclusion removed nothing after 27.11.
2. **The account's identity is limited to channel comments.** Distribution
   identity `366abf01` allows `COMMENT` on `CHANNEL` only.
3. **Both channels with a working discussion fail the publisher preflight**
   for that account:
   - bizarreclubmsk: `ChannelPrivateError` in every run from 28.11 01:14. The
     comment on bizarreclubmsk/8710 was published 27.11 15:50.
   - a_sfera: `ChannelPrivateError` from 30.11 07:30, then
     `TARGET_NOT_FOUND` on post 2151 from 02.12 07:52. The comment on
     a_sfera/2151 was published 29.11 20:59. Discovery still selects 2151 as
     the latest target (`target_published_at` 29.11 11:01).
   - play_hard_community, fem_tut, moscowellebdsm1, Bizarre_afisha:
     `NO_DISCUSSION` or no native message target.
4. **Groups with write access are outside the identity.** findom_gospoja0 and
   poiskrabovirabin pass preflight (`READY`, `STANDALONE_POST`), but their
   plays are BLOCKED with "A Partizan Distribution Identity is required",
   because the identity does not allow `STANDALONE_POST` on `GROUP`.
5. The only READY play is `PAID_CAMPAIGN`, which the sweep never prepares.

The 13:56 UTC play snapshot on 2 December: 11 plays, 1 READY (paid), 10 BLOCKED
(6 × "Telegram comment surface is not verified AVAILABLE", 4 × identity
required, 3 × no native message target; some plays carry two reasons).

### Hypothesis, not verified

Access to both channels was lost within about 10 hours of a published comment.
That pattern fits removal or a ban by channel admins. It is not proven: the
preflight stores only the Telethon error name. To check it, open @a_sfera and
@bizarreclubmsk in the connected account's Telegram app. This trace made no
Telegram call with that session.

## Role of each item named in the task

- **APPROVED `042f1d4f` / action `d5f96cf5`** (a_sfera/2149): approved 27.11
  15:39, refused by the 24 h limit, never retried (the sweep never resumes
  existing actions). No publish receipt exists, so nothing was attempted.
  Since its play was replaced it can never be sent, and the workspace had no
  way to close it. Effect on the sweep: it held a_sfera/2149 for about 3.5
  hours on 27.11; since then it only changed the reason text.
- **DRAFT `0f04fbbb`** (bizarreclubmsk/8707, PREPARED 25.11): same role as
  above; it held `e623900d` on 27.11 only.
- **17 old DRAFTs** on a_sfera/2089 (`59569226`, September–October): saved
  actions from replaced plans. They appear as saved drafts and hold nothing
  current.
- **DRAFT on `74d2f25f`** (`3fbf8543`): belongs to a different product
  (`eb8f160f…`, Reddit paid). It is unrelated to FemDom.
- **125 × ERROR "target already has …"**: the duplicate guard worked as
  designed after a_sfera/2151 was published, until preflight started failing.

## Changes in this PR

- The sweep blames a pending action only when that action holds a READY item.
  Otherwise the SKIPPED reason lists the top blocker reasons of the current
  plays.
- The workspace can close a saved action from a replaced plan. It must still
  be PREPARED or APPROVED, its play must be absent from a readable current
  play snapshot, it must have no publish receipt, and it must be outside the
  customer execution-request flow. A send already waiting for the publish lock
  re-reads the action and stops if it is no longer APPROVED. Closing uses the existing
  `distribution_execution_service.skip`: the action becomes SKIPPED with
  `skip_reason` and `skipped_at`, its experiment becomes CANCELLED, and the
  exact text stays readable in Activity. Nothing is sent.
- Review queue lists those saved actions, with the reason and a Review & close
  button, instead of "No drafts need your review".
- When the publisher preflight confirms the same Telegram user ID, the
  connection's `display_name`/`username` are refreshed with compare-and-swap.
  The session reference and status are never written. This fixes the stale "Sending as" name
  after the account rename.

Not changed: discovery, join and generation policies, identity eligibility, the
1 publish / 24 h limit, manual approval of each text, automatic sending.

## What would unblock drafts (owner decisions)

1. Check whether the account still has access to @a_sfera and @bizarreclubmsk.
2. Decide whether the identity may send standalone messages in the two
   writable groups. This is an identity-policy change, so it needs an
   explicit owner decision.
3. Widen channel coverage (open issue #609).

## Expected runtime evidence after deploy

- Next sweep: SKIPPED decisions no longer cite the DRAFT/APPROVED text while
  no READY play is held; the reason lists blocker counts.
- Review queue shows 19 saved drafts awaiting a decision (17 + 1 + 1 for
  FemDom) instead of "No drafts need your review".
- After the next discovery run (about 6 h), the connection shows the current
  Telegram name/username.
- A new draft appears only after a writable target exists. This PR does not
  promise one.
