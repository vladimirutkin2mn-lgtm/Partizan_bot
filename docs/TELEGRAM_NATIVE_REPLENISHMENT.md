# Telegram registry replenishment: native-first under sparse coverage

## Trigger and source priority

For Telegram products with **zero or more** saved communities, the autonomous
CommunityFirstAudienceIntelligenceEngine:

1. rotates up to three known public handles through the existing read-only
   Telethon known-peer inspector;
2. counts only communities that have confirmed audience fit, a VERIFIED native
   snapshot and no JOIN_REQUIRED restriction;
3. when coverage is below **three** overall or for a selected language, or a permitted
   format is missing, attempts one query
   through the configured Telegram research session;
4. keeps adaptive searches with new hints on the same saved-registry path,
   rather than letting an adaptive round invoke paid web search;
5. runs the existing audience-fit check and upserts accepted discoveries through
   TelegramCommunityRegistry (entity ID / handle aliases are deduplicated);
6. preserves the saved communities even when native expansion fails or returns
   nothing.

A missing format in a saved registry may qualify for optional web research
only under the [paid discovery rules](TELEGRAM_PAID_SEARCH_BUDGET.md).
The search itself cannot join communities, publish or modify profiles.

## Budget, retry, diagnostics

- A measured language shortage or a missing enabled format (channel comments
  or group conversations) permits one distinct search every **six hours**
  after a completed attempt in the same audience scope. The shared product
  clock permits at most **four attempts per rolling 24 hours**. Scheduled,
  manual and adaptive runs, accounts, formats and languages use the same clock.
- With explicitly selected languages the observation must include valid counts
  for all of them. With no language filter an observed format shortage is
  sufficient. The default interval stays at **24 hours** for background
  prospecting, missing counts, changed scope, interrupted or failed attempts.
  A longer Telegram FloodWait always wins.
- If only one format is missing, use explicit terms for that format or neutral
  terms. When both are missing, rotate formats and remember the last language
  for each to break ties. The largest language shortage retains priority.
  An exhausted plan waits for new terms or the weekly expiry.
- Search topics are drawn from at most three ICPs and their existing bounded
  community-first request plans; a normalized SHA-256 query key prevents
  repeating the same query for **seven days**.
- The product clock and one UTC day claim are reserved atomically. Keep the
  original key and `:second`, then use `:third` and `:fourth`. A lost reservation
  ends the attempt. A successful reservation cleans all slots from three days ago.
- Search state is under `telegram_native_replenishment`. It records the
  attempted query, status (STARTED, FOUND, NO_FIT_MATCH, RETRYABLE_FAILED),
  candidate count, error type (not provider secrets), last attempt timestamp
  and recent query hashes.
- A native API error preserves historic VERIFIED snapshots and blocks paid fallback.

## Limits

- **Empty registries now bootstrap with native Telegram search** using the
  same product-level native cooldown, query history and canonical registry.
  A successful native candidate skips all Telegram web discovery for that run.
- Paid Telegram web discovery is **off by default**. Operators may explicitly
  enable the fallback and configure both required budget estimates. The OpenAI web provider is
  atomically limited to **one Telegram query per product per UTC day**,
  including provider failures and adaptive rounds. Other enabled platform
  searches are not affected.
- The budget is a **query-count guard** rather than a verified dollar cap.
  For a monetary hard cap, provider-side billing/spend controls and explicit
  cost reconciliation are still required.
- Catalog/parsers (tgscan, telegram-groups-parser, Telegram-Chat-Scraper) are
  not run by this PR. They must be reviewed for safety, ToS, licensing,
  resilience and canonical deduplication before integration.
- The threshold of three is a provisional coverage gate, **not** evidence of
  three actually executable publication opportunities. Execution preflight
  remains independent and stricter.
- FemDom regression tests use synthetic stored communities and a fake native
  connector, not production client credentials or live Telegram traffic.
- No deployment or production acceptance test is performed by these changes.

## Measuring new channels

The owner sees the number of distinct verified Telegram channels first recorded
during the observed window (up to 72 hours ending at the latest completed search)
with at least one eligible new comment in a final plan during the window. Only
verified peer IDs qualify. Multiple posts, changes of handle, archived drafts
and group targets do not add channels. The private rolling record uses scoped
digests and first-seen times. Only the count and start time reach the workspace.
Earlier releases have no such measurement.

## Regression tests

`tests/test_telegram_native_registry_replenishment.py` covers discovery and
paid gates. `tests/test_telegram_search_rotation.py` exercises the product
clock and rotation. `tests/test_telegram_channel_discovery_window.py` covers
deduplication, scope, retries and expiry.
