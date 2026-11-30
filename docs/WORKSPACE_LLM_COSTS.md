# Daily LLM costs for a private workspace

Results has a separate LLM costs section for the configured operator and workspace.
The existing 7/30-day selector applies; days follow the Results UTC calendar. A
daily row shows recorded OpenAI responses and the estimated USD subtotal; open
the day for discovery, audience analysis, draft preparation and other tracked work.
These estimates describe Partizan's operating costs. They are not charges to the
customer, and never enter Growth Balance, publication costs, CAC or budget decisions.

## Coverage and money

The pilot is prospective. Only explicitly scoped production workflows are
recorded, beginning with recurring Telegram discovery, audience assessment and
draft preparation and the connected workspace's starting-move research/draft
path. Product/opportunity previews before a project is assigned, test and
diagnostic runs, provider calls without a response ID, other providers, and
historical logs are outside coverage. A returned response can be counted even
if its downstream output is rejected. A lost response may still have a provider
charge and cannot be inferred here. The report measures recorded responses only.

Only the token counters, provider metadata, task and derived cost are retained.
The report exposes totals, not request IDs, prompts, output or keys. Scoped
reads cover at most the selected workspace's 30 UTC days. Duplicate responses
are not counted twice. No new OpenAI or Telegram calls are made for this report.

An estimate uses the actual response model and service tier, the uncached and
cached portions of input once each, total output (including reasoning, counted
once), and the reported hosted search calls when a suitable web-search rate is
configured. The write stores the pricing version and subtotal, so later tariff
edits do not rewrite estimates. Unknown pricing, missing counters, unsupported
usage or an out-of-range context make that response unpriced. A day with no
records has no amount; mixed days show the priced subtotal and partial coverage.
This does not reconcile to the provider's invoice.

## Configuration and rollout

The pilot requires both deployment settings:

- `WORKSPACE_LLM_COST_PROJECT_ID`: the selected Partizan workspace UUID.
- `WORKSPACE_LLM_COST_OPERATOR_ACCOUNT_ID`: the Partizan account UUID of the
  operator who owns that workspace. Browser session ownership is also checked.

Neither is set by default. Configure matching values for the API and worker
through the existing deployment environment. Leave them empty to disable the
pilot without changing workflow or publication permissions. Verify the account
and project IDs through the authenticated workspace, without copying credentials
or session cookies. Never put an OpenAI billing or admin key into the browser.

`WORKSPACE_LLM_COST_TARIFFS_JSON` is an operator-reviewed JSON rate card. The
response model and tier must match exactly (including snapshots if returned).
Use decimal USD rates, a dated unique version, a supported context bound, and
the account's applicable processing/region terms. Example shape with **synthetic
rates** only; replace these values before use:

```json
{
  "version": "synthetic-example",
  "models": {
    "example-model": {
      "default": {
        "input_per_million": "1",
        "cached_input_per_million": "0.1",
        "output_per_million": "2",
        "web_search_per_call": "0.01",
        "max_input_tokens": 272000
      }
    }
  }
}
```

If pricing is absent or unsupported, keep collecting responses and label the
amount unavailable. Use the [OpenAI price sheet](https://developers.openai.com/api/docs/pricing)
and the relevant model page for current token and tool tariffs. Only configure
combinations whose usage metadata supports the applicable rates; add a new
version to update rates. An organization cost bucket from the
[OpenAI Costs API](https://developers.openai.com/api/reference/resources/admin/subresources/organization/subresources/usage/methods/costs)
is not a Partizan workspace cost unless the provider scope maps unambiguously
to that workspace. Billing reconciliation and historical backfill are separate.

After deployment and configuration, wait for a normal scheduled search, then
verify a scoped response appears, the operator can open the report, and other
accounts do not see it. Historical totals should remain unavailable. Do not
trigger a search or a publication for this smoke. This change is prepared for
review; production capture and display have not yet been verified.
