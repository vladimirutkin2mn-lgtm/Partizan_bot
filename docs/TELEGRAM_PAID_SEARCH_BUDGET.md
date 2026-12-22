# Paid Telegram web search: operator-estimated budget reservations

The last-resort OpenAI Telegram search is still **off** by default.
To permit a call, three configuration keys must be explicitly set:

```env
TELEGRAM_PAID_DISCOVERY_ENABLED=true
TELEGRAM_PAID_DISCOVERY_MONTHLY_BUDGET_USD=<positive operator allocation>
TELEGRAM_PAID_DISCOVERY_QUERY_RESERVATION_USD=<positive operator per-query estimate>
```

No provider price is embedded in code and no dollar values are assumed.
The per-query estimate is an **operator-set envelope**, **NOT** a
verified API price or a guarantee that the provider cannot charge more.
Do not enable until actual provider pricing, billing alerts and project
allowances have been reviewed. A logical query may cause multiple internal
web-search invocations, so monthly ceilings here bound **planned
reservations**, not an invoice.

## Restricting a pilot to one project

The enable flag and estimates are process settings. Daily claims and monthly
reservations belong to each product. To restrict a pilot, set
`TELEGRAM_PAID_DISCOVERY_PROJECT_ID` to the intended workspace project UUID
before enabling any paid research. An absent or empty value preserves the
existing scope. A malformed value, another project, an ambiguous product
binding or lost search authorization blocks the Telegram query before any
reservation. Setting a project ID alone never activates paid search.

The deployment check reports only booleans for opt-in, scope restriction,
provider configuration, the two positive estimates and whether the full
month allows one reservation. It does not call the provider, validate a
specific project's eligibility, read available credit or expose IDs or keys.

## Searches with saved communities

A registry can have groups and still lack a channel that accepts comments.
The first pass may consider the missing format only when the current registry
check and a recent completed search for the same active project agree on the
shortage. The project must allow automatic Telegram discovery and the growth
mandate must explicitly allow that action. Additional passes with hints remain
free.

A new, conclusive Telegram miss must match the format and language of the
web query. A duplicate-only TGStat page for that format must also be available.
Telegram and TGStat have independent schedules. A TGStat observation may be
reused during its original 24-hour cooldown only with matching category,
product, project, audience, languages and daily claim. A stalled Telegram
query, disabled catalog, new leads or unknown outcome keeps this path closed.

The source report distinguishes these cases from an actual absence of need.
The existing operator opt-in and all reservations below apply unchanged.

## Atomic safeguards

1. Only the genuine `site:t.me` web fallback is gated; the existing
   registry → native Telethon → enabled TGStat checks run first.
   The fallback requires a **recent successful native search that finished
   with `NO_FIT_MATCH`** (within the 7-day native query cache window).
   A native error, FloodWait, unavailable research transport, skipped
   native step or stale historical no-fit state is **not** permission to
   spend money. The engine reports `NATIVE_SEARCH_NOT_COMPLETED`.
   Catalog source failures likewise do not silently authorize paid search.
2. Before calling the paid provider, a stable per-product UTC-day claim
   permits at most one query. Adaptive rounds and concurrent workers
   cannot bypass the claim.
3. An atomic monthly slot is reserved, sized at the configured
   per-query estimate. Each occupied slot counts at its own recorded
   estimate, even if the estimate changes mid-month. A competing worker
   must count an insert it lost before trying the next slot. The maximum
   remains 31 slots. Missing or untrusted amounts block a new reservation.
4. If either estimate is missing, zero, or otherwise invalid, no paid
   request is sent. An explicit denial reason is stored. Exhausted months
   are likewise fail-closed.
5. Failures **retain** the reservation because provider charges may have
   occurred before a timeout. No automatic refund or blind retry.
6. Successful responses record observed token/web-call counts when the
   provider exposes usage. `actual_billed_cost_usd` remains **null** until
   separately verified against actual billing.

## Operational diagnostics

`telegram_paid_discovery_daily_claim`: per-attempt status,
USD operator estimate, provider-error class or observed usage;
`telegram_paid_discovery_month_slot`: stable atomic project-month
reservations; `telegram_paid_discovery_denial`: reasons for
unconfigured/exhausted estimates.

States include `COST_ENVELOPE_NOT_CONFIGURED`,
`MONTHLY_BUDGET_INSUFFICIENT`, `MONTHLY_BUDGET_EXHAUSTED`,
`DAILY_QUERY_LIMIT`, `REQUEST_STARTED`,
`PROVIDER_FAILED_CHARGE_UNKNOWN`, `COMPLETED_BILLING_UNKNOWN`.

No LLM estimates actual billings. Reserving a dollar estimate does not
transfer funds or create an invoice. Provider-side hard account budgets and
reconciliation with billing data are still required to claim **actual
dollar-capped spending** across internal web-search calls.
This PR does not enable any paid requests or FemDom publications.
