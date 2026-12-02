# Workspace navigation organized around the owner's task

Approved HTML prototype: 1 December 2026. This change uses the existing signed-in
workspace, its authenticated data sources and native controls; the prototype's
sample values and simulated actions are not used in the application.

| Surface | User's question | Data and actions |
| --- | --- | --- |
| Overview | How is promotion going? Is something waiting on me? | Shared 7/30-day totals, current Telegram activity, latest confirmed publication and current channel states. A review action moves above the totals only when a current draft is waiting. |
| Review queue | What needs a decision? | Pending community drafts from the active plan. Historical drafts are still readable in Activity. New-project recommendations and execution requests keep their separate existing paths. |
| Activity | What happened, and why? | Saved search progress, history with filters, receipts and other audit evidence. |
| Results | What did we get and spend? | Daily trends, channel and publication results, and scoped daily LLM costs behind a separate disclosure. Model costs do not enter customer spend. |
| Strategy, Channels, Product brief and Project settings | How is promotion planned and controlled? | Existing research, channel permissions, product version/source history, budget and account controls retain their native behavior. |

The sidebar is fixed on desktop. Mobile has direct access to Overview,
Review queue and Results, with the other sections in More. The available
balance links to the existing reconciliation and transaction view.

Telegram review shows the saved discussion context where available. A standalone
group action shows the group as the destination, with no fabricated post.
New copy can be saved on an eligible, unapproved draft, or that draft can be
skipped without excluding the community. An approved action, an old plan, a
separate execution request or a draft bound to a reviewed profile cannot be
silently edited. Editing clears the user's confirmation. Sending still requires
the existing explicit publish request with the exact saved text and target; when
the connected account ID is available the confirmation is tied to it as well.
State changes use a conditional write so competing review decisions cannot
overwrite a newer action snapshot. No change is made to discovery, auto-join,
or the generation and publishing policies.

Verification uses intercepted or fake transports, never a real Telegram account.
Record browser and test results on the PR; a candidate is not a production release.

## Mobile follow-up — 2 December 2026 (MSK)

The owner's 1 December iPhone recording of the live #651 workspace showed
Overview changing geometry after it was already visible (including vanishing
channel cards), the privacy links midway down the empty Review queue, More
inserting rows above and below the main tabs, and Telegram opening partway
down its settings. This follow-up keeps the workspace shell and period control
stable, reserves room for channel cards on first load, and retains the last
cards only while refreshing the same project; an unsuccessful read still has
a distinct retry state. Mobile More opens a separate panel, short pages place
legal links above the tab bar, and entering Telegram returns to the top of
Channels and marks it as current in More.

Synthetic mobile browser checks cover both delayed reads, empty queue footer
placement, More at 320 and 390 px, and Telegram entry from a scrolled Overview.
Telegram settings and sending behavior are unchanged. Production verification
confirmed on 2 December: the public `/version` and `/workspace` release
header both report #652 (`9fc12f3f893ac024bd69c83e696a7d6a2f12c7bc`).

## Results refresh follow-up — 2 December 2026

A second iPhone recording on that release showed the same Results view with
its chart, then a false unreadable state with the totals still visible, then
the same chart again. This is independent of the mobile CSS: the Results
adapter used to clear its snapshot whenever the workspace started a read,
even after core data for that project had already loaded. Restoring saved
research on startup also triggered an unnecessary second workspace read.

Do not reread the workspace after restoring a saved READY report. For other
refreshes of an already open project, retain Results and any visible LLM
report until the new data arrives. Only a real refresh failure may mark the
displayed report as the last loaded data. Switching projects, signing out,
or losing project access discards the previous project's Results data.
The header prefers the selected project's saved name over temporary account
list labels. Verify using delayed and failed reads, plus the real browser
layout with the response held. The production version endpoint confirmed #653
(`dd8e52428f7322986253da42e0738abe2195b04b`) on 2 December.

## Results controls and saved drafts — 2 December 2026

The desktop walkthrough on #653 confirmed that changing the Inspect day
slider updated a value at the far side of the report without highlighting
the corresponding bar. The period selector was separated from its dates.
The same visit found an old approved draft labelled Ready to publish in
Activity; its review correctly blocked sending because it belonged to a
previous plan. The Review queue correctly contained no pending decisions.

Results groups the period selector with its dates. Selecting a day on the
chart highlights it and shows the date, value and measure; keyboard users
can move between days. The report names the displayed measure, including
Publications over time for confirmed work, and uses the existing UTC day
boundaries in publication timestamps as well as chart labels. No changes
to result counting, costs or separate internal LLM reporting.

Activity keeps historical drafts viewable without suggesting an action they
cannot take. Previous-plan entries use Saved draft · Previous plan and
View draft; the Overview no longer mixes an old saved-draft count into the
next action. The empty Review queue points to the latest search. The
backend remains authoritative about approval and publication.

## Latest Telegram search outcome — 2 December 2026 (MSK)

In the live #653 workspace (`dd8e52428f7322986253da42e0738abe2195b04b`),
the 16:56 MSK FemDom search had a completion time and ten saved community
records in source details. That count was not new or writable targets.
The Review queue was empty. A separate saved group showed both “Ready to
publish” and an instruction to check access first. The walkthrough could
not establish what happened between access checks and draft preparation.
No new search or production action was initiated during review.

The existing Overview card reports the last completed run's checked targets
and confirmed write access. Activity separates that run's access breakdown
from the next scheduled search, technical source records, saved targets,
publishing checks and the current Review queue. Historic combined exclusions
do not become confirmed bans; newer records distinguish unavailable writing,
failed checks and other exclusions. Missing telemetry remains unknown.
Discovery and draft preparation run separately and have no durable per-run
draft attribution. The workspace reports current eligible Telegram drafts
as a separate fact and links to Review queue only when there is one.
Saved group access is described as a prior check, without suggesting an
approved draft or that the group was found in the last search.

The operator's manual refresh keeps the last successful result visible during
an attempt and after a failed retry. The `--force` flag bypasses the legacy
success-based cadence. An explicit next attempt time still applies.
On touch screens, opening the result from Review queue leaves only Activity
highlighted in the bottom navigation, through More.

This follow-up is read-only for customers. It does not change run cadence,
scope, membership permissions, drafting, or exact-text approval.
