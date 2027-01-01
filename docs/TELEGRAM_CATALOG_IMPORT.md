# Safe import of Telegram public community catalogs

This stage brings **exported community identities** into the existing
`TelegramCommunityRegistry`. No third-party crawler is executed and no Telegram
credentials, sessions, participants, messages or contacts are sent to a new
provider.

## Supported export shapes

- `chatman-media/telegram-groups-parser`: exported `groups.json` array with
  `username`, `title`, and `type` (group / supergroup / channel).
- `MakazhanAlpamys/Telegram-Chat-Scraper`: `verified_chats.json` object
  with a `groups` array, `username`, `title`, `description`, and
  `is_group=true`. No participant/user exports are accepted.
- `tgscan`: **metadata-only** support for an explicit JSON `results`
  array with `username`, `title`, and `type`. The project has no
  documented stable export contract, so this is a manual normalization format,
  **not** an API integration.

Unknown schemas and invitations are skipped; lists over 200 records or JSON
over 1 MB are rejected. Public usernames are validated and case-normalized.
No catalog-provided numeric chat ID is trusted as a native Telegram entity ID.

## Reviewed public links

Use `--source approved-links` for an operator-reviewed list of public
communities from sources that permit reuse. This is a private JSON file.
Keep it outside the repository. A synthetic example follows.

```json
{"rows":[{"url":"https://t.me/BooksCommunity","type":"channel"}]}
```

Each row needs exactly a direct URL and a type of `channel` or `group`.
A username alone cannot prove that the destination is a community.
Exclude personal accounts and check the source before import.
Preview counts valid distinct addresses offline. It cannot establish
novelty against production. An authorized commit through the CLI requires
persistent storage and the verified product UUID. It skips restricted and
existing handles and only inserts research leads. Repeat imports do not
replace earlier decisions. [Tests](../tests/test_telegram_approved_links.py)
cover the preview, duplicate, access restriction and native check.

## Private pilot review

The candidate adds a private owner page at `/operator/telegram-candidates`.
It has no menu entry. Use only with an explicit instruction for the pilot,
after checking the deployed release and that no search experiment is running.
Use the pilot owner's existing session on the configured HTTPS origin.

1. Paste the five agreed public channel URLs, one per line. Only the fingerprint
   of the complete normalized batch is in the code. Keep the list private.
2. Review the server's decisions against current and historical names and sender
   restrictions. This step makes no registry changes. If all are skipped, stop.
3. Verify the version and scope. Check the confirmation box and submit once within
   ten minutes. A scheduled search lock or changed access can invalidate the review.
   The transaction stores only new research records, aliases and a count receipt.
4. After an uncertain response, use a fresh GET on the original path to check the
   receipt. Do not resubmit. Resolve an inconclusive outcome before doing more work.
   A code rollback leaves committed data in place. Preserve the receipt.

The route makes no Telegram or model calls. It does not trigger a search, join,
draft or send. Later ordinary checks may consume existing evaluation budgets.
Count new eligible Telegram IDs and accessible targets separately from staged rows.
The route does not accept subsequent batches or authorize external collection.

## Private Tavily candidate comparison (read-only)

The isolated 20-query connector trial produced 44 syntactically valid unique
public handles. On 1 January 2027 the existing owner GET projection contained
70 current handles; two matched, and 42 were not observed. A missing current
handle does not prove a new Telegram identity. Both matches had confirmed
audience but required a new access check.

The separate private page at `/operator/telegram-candidates/compare` is a
read-only comparison for this exact batch and the configured FemDom owner.
It accepts the normalized 44 handles from the private pilot journal (one
per line) via a same-origin POST; the repository contains only a
fingerprint, no list. It does **not** accept the old five-link import batch,
perform import, register a lead, create a search claim, join, draft or send.
Only requests from the current owned project/session and configured pilot
owner are accepted. The result is an aggregate/indexed comparison
of saved registry/index and restrictions, not a Telegram lookup. No secrets,
native Telegram identifiers, saved content or candidate handles are displayed.
The read operation is scoped to an isolated PostgreSQL repeatable-read,
read-only transaction with a bounded statement timeout. Failure or
unavailable scope gives no successful comparison.

A registry-index match is historical saved evidence; a saved restriction
is not a check on live Telegram. A handle missing from the available index
is still only a candidate: aliases may be incomplete, a handle may have
changed owner, rights/activity/audience are not verified. No status here
grants posting or import authority. A later native identity and suitability
check, including platform permissions, needs separate scope.
Do not add external requests or expenses as part of this page.

The comparison is a candidate in a PR, not a deployed capability. Before
running it, verify the exact deployed SHA, approved batch fingerprint,
current session/scope and the read-only contract. Do not run if accepting
the release would interrupt an approved observation. No business data
records should change before or after comparison. Report every status and
unknown; do not treat missing values as zero.

## Operator workflow

Start in preview mode (the default):

```bash
python -m app.telegram_catalog_import \
  --product-id <UUID> \
  --source telegram-groups-parser \
  --file /secure/path/groups.json
```

If the preview looks correct, run the same command with `--commit`.
That operation writes **unverified** communities to the product's registry.
They are not automatically audience-fit, published, joined or usable as
comment/reply targets.

Over later refreshes, the existing native Telegram inspector rotates through
known public handles in batches of three. A community is promoted to confirmed
fit only if authoritative native title/about/recent context overlaps the
product-and-ICP search anchor. Native-verified but unrelated catalog entries
remain RESEARCH_ONLY without an action target.

The importer is deliberately separate from the live-discovery service: catalog
exports must be supplied, reviewed and committed explicitly. There is no
periodic scraping, external catalogue requests, session sharing or automatic
expansion into large uncontrolled Telegram searches.

## Third-party code and safety

- `tgscan/tgscan` is GPL-3.0: do not vendor or embed its implementation
  without a separate licensing review.
- `Telegram-Chat-Scraper` publishes an MIT license but its optional participant
  enumeration is **outside scope**. Only community metadata may be imported.
- `telegram-groups-parser` did not advertise a recognized license at the time
  of review; do not copy its implementation into Partizan.
- Imported data are source evidence, **not verified Telegram permission**.
- Preview and unit tests use local synthetic export payloads; they do not run
  any live Telegram search, scraping, publishing or account mutation.

## Pending work

Automated catalog ingestion (with source provenance, refresh interval, source
availability checks, consent/ToS handling and hard budgets) has not been
activated. Do not enable by simply copying an unreviewed third-party crawler.
