# Bounded TGStat public catalog source

Telegram discovery can supplement its saved communities and native Telegram
search with TGStat. Only the canonical `TelegramCommunityRegistry` receives
these leads. Publication and paid web research retain separate permissions.

## Read path

`TGSTAT_PUBLIC` reads at most **one public ranking HTML page per product
per UTC day**, from the fixed host `tgstat.com`. Pages use only a
supported topical category and the public listing for the missing format.
When both formats are missing, successive attempts alternate channels and groups. No LLM, API token, login, user roster, or
CAPTCHA bypass is used. Unknown categories are reported and skipped.

The category map is deliberately small: erotica, tech, business, marketing,
education. A missing match never falls back to a generic unrelated ranking.
Page parsing accepts only TGStat `/chat/@handle` and
`/channel/@handle` references and stores a source-bound URL.

Production Compose enables this source when the deployment variable is absent.
Local and non-Compose settings retain their default of `false`. Set the following
in the deployment environment to disable the source and recreate the services.

```env
TELEGRAM_CATALOG_DISCOVERY_ENABLED=false
```

Older environment templates set this value explicitly. Deployment preserves
that setting and prints a warning if the worker reads `false`. Check the
effective worker value before expecting requests. Only an operator who
wants to enable it should remove an old override or set it to `true`.

## Fail closed and restore

A request is reserved atomically in `telegram_tgstat_catalog_daily_claim`;
status/progress is persisted in `telegram_tgstat_catalog_run`:

- source, category, group/channel rotation, attempt count, last attempt and
  next allowed attempt;
- status `RUNNING`, `STAGED_UNVERIFIED`, `TGSTAT_HTTP_403`, `TGSTAT_HTTP_429`, `TGSTAT_HTTP_503`,
  `FORMAT_UNKNOWN`, `SOURCE_UNAVAILABLE`, `RETRYABLE_FAILED`,
  `NO_VALID_COMMUNITIES`, `NO_NEW_COMMUNITIES`, `RESPONSE_TOO_LARGE` or `NOT_DUE`;
- number of catalog requests and staged candidate handles.

The next check is allowed at the later of the 24-hour Partizan deadline
and the server deadline. A valid Retry-After can contain seconds or an HTTP
date. The store keeps normalized deadlines only. It discards the response
body and raw headers. A later pass on cooldown can show the previous result
without counting another lookup. Historical `SOURCE_THROTTLED` records
cannot identify which HTTP error occurred.

| HTTP response | Meaning in the report |
| --- | --- |
| 403 | TGStat denied access. The reason for the denial is unknown. |
| 429 | TGStat limited the request rate. |
| 503 | TGStat was unavailable for this request. |

A failure, unreadable page or unexpected format cannot authorize a paid search.
If a valid page contains only known handles, the worker may reuse that
observation during its 24-hour cooldown. The product, project, audience,
languages, format, category and request reservation must still match.
This avoids waiting for both Telegram and TGStat to become due together.
The paid web stage continues to require its own permissions and budget.

A staged candidate is `NOT_CHECKED` and `RESEARCH_ONLY`, never
`VERIFIED` or `READY`. The existing batched Telethon known-peer
inspection must verify community identity and audience fit in a subsequent
cycle before the candidate is considered qualified; publishability still
requires publisher-account-specific preflight.

## Explicit limitations

- This is **one category-page source**, not a general keyword or geographic
  search; it may return no suitable community or fail against TGStat markup.
  Such limitations are recorded rather than papered over.
- No tested live TGStat/TGStat API response is claimed; tests use an offline
  HTML fixture and fake transports. No scraping or paid search was run while
  implementing this PR.
- No TGStat API Stat subscription/token is used (its `channels/search`
  requires a subscription). If enabled and network access is unavailable,
  the source records a retryable failure rather than pretending success.
- Cost controls are per logical HTML request, not a verified dollar
  charge. Source operator costs, attribution and finer-grained queue
  states are future stages of the full requirement.
- This PR does not auto-enable existing AUTO channels or FemDom publishing.
  DEBUG_REVIEW remains under separate owner approval.
