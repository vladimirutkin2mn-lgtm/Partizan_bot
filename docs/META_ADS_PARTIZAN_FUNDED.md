# Partizan × Meta Ads — owner-funded distribution exploration

**Date:** 2026-11-08  
**Status:** working proposal for `Партизан_мета`; not an approved implementation or production readiness claim.  
**Scope:** paid ads on Facebook and Instagram through Meta Marketing API, with Partizan operating and eventually paying for the media.  
**Hard boundary:** do not activate paid spend or bypass existing `settlement_ready` safeguards without a verified alternative funding/settlement path and explicit authorization.

## 1. Product hypothesis

Client selects paid acquisition through **Meta (automatic)**, **Facebook only**, and/or **Instagram only** (user-facing channels may be shown as separate toggles, implementation should enforce a single consistent platform/placement configuration). Partizan handles product analysis, audience research, campaign preparation, creative, placements, execution, reporting, and bounded optimization. The client does not need to learn Ads Manager.

**Meta Ads is one advertising provider, not separate Facebook and Instagram ads APIs.** The delivery platforms are configured through ad-set placements. The advertiser identity (Facebook Page and optionally Instagram professional account) is a separate concern.

Initial mode: operator-owned Partizan Meta Business Portfolio/ad account and a Meta-accepted company payment instrument, with a single **internal owner dogfood** project. Multi-client use must not simply put every brand in one anonymous common ad account.

## 2. Three independent ownership dimensions

1. **Ad-account owner:** Meta Business Portfolio and ad account that own campaigns, spending history and account-wide controls.
2. **Payer:** the party and instrument actually billed by Meta. This need not be the customer, but a Partizan company payment method must be accepted by Meta for the account's jurisdiction/currency.
3. **Public advertising identity:** the Facebook Page and Instagram identity under which the audience sees a sponsored post. This is not automatically Partizan just because Partizan pays.

Do not conflate the three dimensions or assume a Partizan-operated ad account lets us advertise under a client's Instagram handle without explicit asset rights. Do not create fake brands, impersonate clients, or bypass platform verification.

### Initial and scale models

| Mode | Account | Billing | Public ad identity | Recommendation |
|---|---|---|---|---|
| Owner dogfood | One Partizan ad account | Partizan corporate accepted method | Authentic Partizan-owned/authorized Page, Instagram identity if needed | **First test only**, no customer funds |
| Multi-client Partizan-funded | Prefer dedicated ad account per client under an eligible Partizan business structure, subject to Meta account limits/policies | Partizan corporate payment method / eligible rail per account | Genuine client-authorized Page/IG or transparently identified Partizan discovery identity | Target hypothesis; validate eligibility and management burden |
| Partner/client account fallback | Client account shared with Partizan as business partner | Either client billed or separately agreed eligible Partizan billing arrangement | Client brand Page/IG | Alternative for account limits, restrictions or offboarding |
| One shared Partizan account for all clients | Shared account | Shared billing | Mixed brands/identities | **Do not scale with this default**: mixed analytics/history, account-policy and client-isolation risk |

Meta/agency standards and regional restrictions require operational validation; the target multi-account structure is **not yet verified** for the connected Partizan account.

## 3. Findings from current `main`

**Already in code:**
- `app/meta_marketing_api.py` can create PAUSED Campaign → Ad Set → Ad Creative → Ad, update status and query campaign state/insights.
- `app/meta_paid_control.py`, `app/paid_activation.py` and the paid lifecycle provide exact-budget authorization, account spend observation, pause/emergency stop and reconciliation scaffolding.
- `app/customer_meta_oauth.py` and `app/customer_meta_guided_setup.py` support customer OAuth, Business/Page/ad-account discovery and asset readiness.
- `app/paid_provider_connections.py` stores a product-scoped Meta connection, with Page ID, optional Instagram actor ID and a token reference.
- `app/growth_balance*.py` and `docs/GROWTH_BALANCE_ISSUING.md` describe customer-funded Growth Balance plus a **separate** provider spending rail.
- `docs/INSTAGRAM_MVP.md` explicitly assumes **client-owned** Meta advertising account for paid Instagram, which is different from the newly proposed operating model.

**Current limitations that matter here:**
- `app/meta_marketing_api.py` has `objective=OUTCOME_TRAFFIC` and `optimization_goal=LINK_CLICKS`, broad geography and a default image; it does **not** currently put explicit Facebook-only vs Instagram-only `publisher_platforms`/placement policy in ad-set targeting.
- Current Meta paid connection is keyed to `DistributionPlatform.INSTAGRAM`; Facebook-only and unified Meta must be modeled explicitly without duplicating provider logic.
- No complete Meta Pixel/CAPI-to-optimization-event campaign loop is proven; Partizan's own downstream conversions and Meta's click optimization must not be presented as the same signal.
- Existing customer Meta OAuth setup is built around customers connecting their own accounts; the Partizan-owner route should use its own securely permissioned credentials/assets and not force customer OAuth.
- `docs/CUSTOMER_AUTOPILOT.md` and the current UI/onboarding expect customer Meta connection; this must be made conditional on the chosen operating mode.
- `docs/GROWTH_BALANCE_ISSUING.md` says Stripe Issuing is the *planned* funding rail, not proof of an active Meta payment method. Card attachment is not automated.
- `docs/CURRENT_STATUS.md` and open **issue #160** state `settlement_ready=false` must prevent customer autonomous paid acquisition. Code tests cannot prove production card acceptance, live campaign delivery or finance reconciliation.
- Historical internal dogfood successfully reached Meta account/Page connection, but *no verified paid campaign* is established by repository artifacts.

**Do not remove historical customer-owned path.** Design an `OWNER_FUNDED` execution mode alongside `CUSTOMER_ACCOUNT` and make the payment and identity contracts explicit.

## 4. Proposed end-to-end workflow

```mermaid
flowchart TD
    A[Client URL / product description] --> B[Product Understanding]
    B --> C[ICP + geographic/offer/policy checks]
    C --> D{Paid channel selected}
    D --> E[Meta AUTO / Facebook only / Instagram only]
    E --> F[Select authorized Meta ad account + Page / IG identity]
    F --> G[Objective + placement + budget strategy]
    G --> H[AI text + image/video creative + destination URL]
    H --> I[Meta campaign/ad set/creative/ad created PAUSED]
    I --> J{Spend/identity/policy/settlement readiness and authorization}
    J -- No --> K[Blocked / actionable diagnostics]
    J -- Yes --> L[Activate bounded paid experiment]
    L --> M[Meta insights + actual provider billing]
    M --> N[Partizan visits / signup / activated / paid events]
    N --> O[Attribution, CAC, ROAS, creative and audience learnings]
    M --> O
    O --> P[AutoResearch: continue / revise / stop / bounded scale]
    P --> G
```

### What Partizan sends to Meta

At minimum:
- authorized ad account; campaign name, auction buying type, objective, relevant special ad categories;
- ad set geography/audience, `publisher_platforms` and eligible positions, event/optimization goal, bid strategy, schedule and budget;
- permitted Page/Instagram identity, image/video assets, copy, headline, CTA and real destination URL;
- PAUSED object creation first; activation only across established authorization and billing gates.

What Partizan reads: configured/effective states, impressions, clicks, spend, CPM/CPC/CTR, eligible Meta conversion insights, delivery/ad review errors, and account/billing state where accessible. Partizan's independent downstream funnel must be tied back to campaign/ad identifiers and real click/campaign attribution.

### Useful Meta products

- **Ads Manager / Business Suite:** business assets, payment-method attachment, billing controls and manual supervision.
- **Marketing API:** programmatic campaign creation, changes, state and Insights.
- **Advantage+ placements:** automatic distribution across eligible Meta surfaces.
- **Manual placements:** Facebook-only/Instagram-only controls where supported by objective and creative.
- **Meta Pixel / Conversions API:** conversion data for website/event optimization, requiring an authorized dataset, technical setup, and appropriate privacy/consent handling.
- **Meta Ad Library:** competitor creative research, not a source of unrestricted performance data.
- **Instant Forms / Leads and related APIs:** optional for future lead acquisition if product and privacy model support it.

## 5. Payment hypothesis and test sequence

### Phase 0 — read-only validation
Check whether the Partizan Business Portfolio, ad account, genuine Page/IG identity, developer app and system-user or operator access currently support the proposed owned model. Verify country, currency, payment options, advertising restrictions, account limits, any account quality holds, API scopes/tier, and permitted advertiser identity. Do not invent a way to replenish a 'Meta wallet' via Marketing API; payment methods and prepaid balance availability vary by account.

### Phase 1 — one operator-funded real campaign
For **Partizan's own product or another explicitly authorized first-party test only**, configure an eligible Partizan corporate payment method *inside Meta's approved billing UI*. Do not ask for PAN/CVC in chat or GitHub. Bind the actual billing account to the test in the internal operator record. Choose a small explicit spend limit and verify Meta campaign state, ad review, spend and pause. Use a separate controlled internal dogfood authorization path **only if developed/reviewed**; do not temporarily force `settlement_ready=true` or abuse customer Growth Balance. Capture invoices/charges and reconcile with API spend.

### Phase 2 — customer-funded execution with Partizan payment
Customer pre-pays Partizan Growth Balance if the legally/operationally supported checkout is available. Partizan separately funds Meta provider charges. Customer ledger budget, provider campaign budgets, payment method/card limits and reconciled billing are separate checks. Require a per-project allocation, spend/fee/refund accounting, reservation strategy for Meta billing lag and automatic stop mechanisms. The current 10% management fee is charged on actual media spend, not on top-up. Production activation stays blocked until the replacement/Issuing rail is verified; #160 remains open.

### Phase 3 — scalable account and brand isolation
Determine permitted creation/allocation of ad accounts in the Partizan portfolio and client-authenticated identity assets. Use per-project account or an approved partner fallback. Add monitoring of account restrictions, API token lifecycle, billing failure, disputes, customer offboarding, and legal/tax ownership.

**Important:** Meta can reject payment methods, restrict accounts or disallow advertising by jurisdiction/category. Switching from client to Partizan billing is not a guaranteed fix and must not be used to evade geographic restrictions or ad review.

**Russian-jurisdiction gate:** Meta's March 2022 published restriction says advertisers in Russia could no longer run ads and ads targeting people in Russia were paused. Russian Federal Antimonopoly Service guidance of 2026-03-25 states that advertising on Facebook/Instagram remains prohibited for advertising within the scope of the Russian advertising ban effective 2025-09-01. Require a real legal review of advertiser jurisdiction, provider eligibility and target regions before any launch, not payment/workaround instructions. Sources: [Meta statement](https://about.fb.com/news/2022/02/metas-ongoing-efforts-regarding-russias-invasion-of-ukraine/), [FAS 2026 clarification](https://www.consultant.ru/document/cons_doc_LAW_529901/).

**Category gate:** Meta Advertising Standards restrict/prohibit promotion of adult products and services; classify the promoted product and its actual landing page before offering Meta Ads. Do not attempt to circumvent disapproval by softer copy or replacing ad identity. [Meta ad standards (archived excerpt)](https://archive.is/SEO4b).

## 6. Development backlog (proposed)

| Priority | Task | Existing base | Proof of done |
|---|---|---|---|
| P0 | Verify Partizan-owned business/account payment and ad identity readiness | Prior owner dogfood and guided setup | Read-only documented account/Page/payment access and legitimate source identity |
| P0 | Define explicit owner-funded vs customer-owned execution and no-bypass spend guards | `paid_activation.py`, #160 | Unit tests that lack of verified rails always blocks customer spend |
| P0 | Separate Meta provider from FB/IG delivery and add placements policies | `meta_marketing_api.py`, `paid_provider_connections.py` | FB-only, IG-only, AUTO API requests tested, forbidden combinations blocked |
| P0 | Explicit customer ↔ ad account ↔ Page/IG identity bindings | Provider connections/runtime store | No campaign can use another project's identity or payment scope |
| P0 | Real creative / objective validation and ad-review preflight | Campaign + creative generator | Campaign created PAUSED with attributable destination |
| P0 | One authorized, capped Partizan internal dogfood ad | Paid-control and Insights | Real ad approved/delivered; bill, spend, stop and attribution reconciled |
| P1 | Spend ledger by project and Meta billing reconciler | Growth Balance/paid control | Daily and charge-based reconciliation, budget reserves, refunds, fee only on actual spend |
| P1 | Conversion optimization with Pixel/CAPI or supported equivalent | Existing product events | Meta receives permitted conversion events, deduped; business KPIs remain separate |
| P1 | Autonomous A/B creative/placement tests with learning | Growth Manager/AutoResearch | Real comparison using attributed conversions and explicit safety bounds |
| P2 | Multi-client production isolation and onboarding | Business/OAuth guided setup | Separate accounts where allowed, recoverability and offboarding tested |

## 7. Decisions not yet made

1. Should first campaigns be under a **Partizan-branded discovery identity** (transparent sponsor) or under actual **client-authorized brand Pages/Instagram profiles**? Different conversion/trust consequences.
2. Can Partizan's existing Business Portfolio open dedicated ad accounts per client, and is this allowed for the actual legal/jurisdictional arrangement?
3. Which legitimate company payment method can Meta accept and charge for the Partizan account? Do not assume Stripe Issuing cards are accepted without a live test.
4. Can we initially use an operator-owned billing instrument as a manually verified managed rail before Stripe Issuing, or must the automated rail be in place for customer-paid runs? Requires explicit accounting/control design.
5. First Meta objective: traffic (available code) versus leads/sales (needs conversion or form integration), with budget-dependent eligibility.
6. What content categories/regions will be excluded? Meta ad standards prohibit adult products/services and have jurisdictional limitations; these are eligibility gates, not just copywriting guidance.

## 8. External references (checked 2026-11-08)

- [Meta official Marketing API Postman](https://www.postman.com/meta/facebook-marketing-api/documentation/0zr4mes/facebook-marketing-api-mapi)
- [Meta developer update: Marketing API Access Tier — May 4, 2026](https://developers.meta.com/blog/updates-to-ads-management-standard-access-feature/)
- [Meta Ads Manager / Ad Library](https://www.facebook.com/ads/library/)
- [2026 agency account separation discussion](https://www.kitchn.io/blog/how-to-manage-facebook-ads-for-clients)
- [Meta Ads conversion/lead generation guidance](https://about.fb.com/ltam/wp-content/uploads/sites/14/2023/11/LeadGenerationGuide.pdf)

## 9. Non-actions of this document

No production code/configuration changes, no OAuth/token changes, no payments, no spending activation, no brand Page/Instagram creation, no customer funds collected, and no guarantee of Meta approval. A development PR implementing this scope needs separate review and live-account verification.
