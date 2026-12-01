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
