---
name: filing-fetch
description: Fetch or reuse a company financial filing through company-wiki. Use when revenue-forecast, invest-* or industry-research needs an annual, quarterly, semi-annual or regulatory filing. Reuses existing originals first and routes missing filings to configured CN/HK/US providers within the task acquisition intent and resource limits.
---
# Filing Fetch

On-demand, market-routed fetch of a company financial filing into the shared
`company-wiki` catalog, with **reuse-first** semantics so the same filing is
never downloaded twice.

Two request schemas are accepted:

| Schema | Status | Download intent | Result |
|---|---|---|---|
| `2.0` | **recommended** | one `filing_intent`, bounded by `acquisition_limits` | pathless `source_ref` candidate |
| `1.2` / `1.1` | legacy, thin compatibility | the `--allow-download` flag plus explicit resource limits when acquiring | path-bearing handle |

New callers use `2.0`. The older schemas keep working for existing callers and
retain their result shapes. Legacy acquisition requests may provide the same
validated `acquisition_limits` object; existing read-only reuse does not need it.

For scheduled company-roster refresh, use the separate FF control and tick
entry point. It shares the native job store, with standalone exact-period
transcripts and CWP-owned reading. The deployment and opt-in Windows task
are described in [Scheduled document refresh](docs/scheduled-refresh.md).

## Routing: filings vs historical statement values

| The task needs | Entry point |
|---|---|
| The **original filing document** (PDF/HTML annual, quarterly, regulatory filing) or its narrative | `scripts/fetch_filing.py` (this file's main command) |
| **Standalone exact-period earnings-call transcript** (`reuse_only` local-first, `$0`, decoupled from filing fetch) | `scripts/fetch_transcript.py` (see the standalone transcript section below) |
| **Historical financial statement VALUES** for a company (`CN`/`US`/`HK` — income statement / balance sheet / cash flow rows across periods) | `scripts/fetch_statements.py` (see the section below) |

A company task that needs both calls each entry point once, independently —
`fetch_statements` never downloads PDFs and `fetch_filing` never fetches
statement datasets. Do not attach a full-history statements request to a plain
filing download, and do not use statement rows as a substitute for the original
filing when the task cites the document.

## Task authorization and acquisition intent

An authorized company task covers the bounded source acquisition needed for that
task through the currently configured providers. Carry forward the user's
existing session authorization; do not ask again for each filing or supplier,
create an authorization file, or require a canary or human sign-off. Derive
`reuse_only` or `fetch_if_missing` from that task scope. A reuse-only task stays
reuse-only.

Use the current provider configuration, credentials and cumulative budget,
including recorded or unknown prior usage. Keep the request's byte, time and fee
ceilings and normal platform security review. Missing configuration, unsupported
capability, account rejection or exhausted budget is a named gap; it does not
justify selecting an unconfigured provider, purchasing access or inventing a new
budget.

## Required workflow (schema 2.0)

1. **Validate request** — unknown fields are rejected, `company_query` is
   required (`entity` + `security_id` are forbidden), dates are `YYYY-MM-DD`,
   and `filing_intent` must be `reuse_only` or `fetch_if_missing`.
2. **Identify** the company (fuzzy name / brand / ticker) to **one verified,
   active security** with a canonical `market` + `security_id`.
3. **Derive one download intent** — `filing_intent` is the only authority.
   The CLI and the library both derive from it, so the same request behaves
   identically whichever entry point is used; an `allow_download` argument
   that contradicts it is a `request_error`, never a second, silently
   different decision.
4. **Reuse existing originals** — query company-wiki for a local source candidate.
   A hit returns immediately without another preparation or download. For explicit
   v2 `reuse_only` misses, CWP performs bounded local metadata reconciliation
   (including legacy metadata-only retirement) and then FF queries again. This may
   update catalog metadata; it never downloads. Unknown date, withdrawn source,
   damaged bytes or ambiguous identity remain named gaps. Consumers still verify
   the exact source bytes through the public reader.
5. **Ensure (download)** — only for `fetch_if_missing`. company-wiki chooses
   the configured market provider and registers immutable original bytes and
   provenance through its storage layer. Consume the resulting logical source
   reference; do not derive or scan provider output directories. The request's
   byte, time and fee ceilings travel on this call (see *Acquisition limits*).
6. **Return the result** — either a capture-ready `source_candidate` or an
   honest `gap`. A gap the producer still reports is never rewritten into a
   capture that did not happen.

## Acquisition limits

`filing_intent: "fetch_if_missing"` **requires** `acquisition_limits`.
Any `reuse_only` request — both `mode: "exact"` and `mode: "latest_as_of"` —
**may omit** `acquisition_limits` (because reuse never downloads original
bytes); if supplied on `reuse_only`, its shape is still validated so one
caller payload can serve both intents. Legacy 1.1/1.2 can also supply this object when explicitly
acquiring. Explicit limits are never widened. Old schema 1.2 scopes without
this object retain their supplied byte cap, the remaining FF request deadline,
and a zero provider-fee cap; schema 2.0 `fetch_if_missing` always requires the complete object:

| Field | Rule |
|---|---|
| `max_bytes` | positive integer (not a bool) |
| `timeout_seconds` | positive finite number (int or float, not a bool) |
| `max_cost_usd` | non-negative decimal string, at most two decimals, passed through unchanged |

The three ceilings are forwarded to company-wiki's single `ensure` transaction as
`--max-download-bytes`, `--max-download-seconds` and
`--max-download-cost-usd`. They are not decorative: filing-fetch's own
subprocesses share one deadline, computed as the **smallest** of

- what remains of the global deadline (`--timeout-seconds`, default 900),
- the configured `timeout_seconds` budget,
- the request's own `acquisition_limits.timeout_seconds`.

Every company-wiki subprocess of that request inherits the same deadline, and
its stdout is capped at a fixed byte ceiling. On timeout filing-fetch
terminates the process it started and touches nothing else; a child that
exits non-zero or returns an oversized body fails by name.

The identity of a request (`Request ID`) never carries resource ceilings, and
a ceiling is never silently widened, reformatted or dropped.

> **Producer note.** company-wiki must accept the three `--max-download-*`
> flags. While it does not, a `fetch_if_missing` request fails with a named
> error rather than being re-sent without its ceilings, downgraded to `1.x`,
> or reported as a completed capture.

## Command

Read the request from stdin (or `--request-file`). Default is **existing-original reuse with zero downloads**. Explicit v2
reuse may reconcile local catalog metadata; the source-query itself stays read-only. For schema `1.2`/`1.1` add `--allow-download` only when a missing
filing should actually be fetched; for schema `2.0` the flag is ignored — the
request's `filing_intent` is the intent.

- `--timeout-seconds` — overall deadline for the request (default 900).
- `--source-ref-v2` — return a pathless source reference for a later
  company-wiki read (implied by schema `2.0`).
- `--debug` — include the per-candidate exclusion trace in a `not_found`.

```bash
# Recommended (schema 2.0): bounded reuse-first fetch.
echo '{
  "schema_version": "2.0",
  "company_query": "AMD",
  "market": "US",
  "document_kind": "annual_report",
  "mode": "exact",
  "fiscal_year": 2025,
  "as_of_date": "2026-09-29",
  "filing_intent": "fetch_if_missing",
  "acquisition_limits": {"max_bytes": 5000000, "timeout_seconds": 60, "max_cost_usd": "1.00"}
}' | python scripts/fetch_filing.py --timeout-seconds 300

# Recommended (schema 2.0): existing-original reuse; may reconcile metadata, never downloads.
echo '{"schema_version":"2.0","company_query":"AMD","market":"US","document_kind":"annual_report","mode":"exact","fiscal_year":2025,"as_of_date":"2026-09-29","filing_intent":"reuse_only"}' \
  | python scripts/fetch_filing.py --timeout-seconds 300

# Legacy (schema 1.2): explicit flag instead of a filing_intent.
echo '{"schema_version":"1.2","company_query":"贵州茅台","market":"CN","document_kind":"annual_report","mode":"exact","fiscal_year":2024,"as_of_date":"2026-07-18","acquisition_limits":{"max_bytes":5000000,"timeout_seconds":60,"max_cost_usd":"0"}}' \
  | python scripts/fetch_filing.py --allow-download --timeout-seconds 600
```

### Request (schema 2.0) — recommended

Precise fields. Unknown fields are rejected.

| Field | Required | Notes |
|---|---|---|
| `schema_version` | yes | `"2.0"` |
| `company_query` | yes | Fuzzy name / brand / ticker; `entity` + `security_id` are *forbidden* |
| `document_kind` | yes | `annual_report`, `semi_annual_report`, `quarterly_report`, … |
| `as_of_date` | yes | `YYYY-MM-DD` |
| `filing_intent` | yes | `reuse_only` (`acquisition_limits` optional for both `exact` and `latest_as_of`) or `fetch_if_missing` (requires `acquisition_limits`) |
| `mode` | no | `exact` (needs `fiscal_year`) or `latest_as_of` (forbids `fiscal_year`) |
| `fiscal_year` | no | Integer (rejects bool) |
| `market`, `exchange` | no | Hints only — identity stays verified/active |
| `form_type`, `fiscal_period`, `language`, `provider`, `provider_document_id` | no | |
| `acquisition_limits` | for `fetch_if_missing` | exactly `max_bytes` + `timeout_seconds` + `max_cost_usd` |
| `companion_transcript` | no | Independent transcript request, see below |

### Companion transcript (`companion_transcript`)

The filing and the earnings-call transcript are **independent results**: a
transcript failure never rolls back a successful filing, and a non-fatal filing
outcome (`gap`, `not_found`, `ambiguous`) never drops a requested `reuse_only`
companion transcript lookup when verified company identity is already
available. On `provider_unavailable` (including `provider_entitlement_required`),
a clear non-leaky `hint` notes that local company-wiki reuse was checked first
(`$0`) and external provider entitlement is missing, so downstream callers can
record `latest_earnings_call: not_available` cleanly without treating it as a
crash.

### Standalone transcript lookup (`scripts/fetch_transcript.py`)

Query or reuse an exact-period earnings-call transcript directly without
bundling a filing request. Local `company-wiki` reuse (`$0`) is always checked
first; `intent` defaults to `reuse_only` (no `acquisition_limits` required),
and `acquisition_limits` is required only when `intent == "fetch_if_missing"`.

```bash
# Direct CLI flags (local-first reuse_only, $0):
python scripts/fetch_transcript.py --company-query SPGI --market US --fiscal-year 2026 --fiscal-quarter 3 --as-of-date 2026-12-28

# JSON stdin (schema ff-transcript-query/1):
echo '{"company_query":"SPGI","market":"US","fiscal_year":2026,"fiscal_quarter":3,"as_of_date":"2026-12-28"}' \
  | python scripts/fetch_transcript.py
```

Business statuses (`reused`, `downloaded`, `unknown_publication`, `not_found`,
`provider_unavailable`, `provider_timeout`, `ambiguous`, `contract_pending`)
exit `0`; `request_error` / `config_error` / `identity_error` / `upstream_error`
exit `2`; unexpected fatal crashes exit `1`.

| Field | Required | Notes |
|---|---|---|
| `intent` | yes | `reuse_only` or `fetch_if_missing` |
| `fiscal_year`, `fiscal_quarter` | for any fetch | Both must be present and exact. A year **without** a quarter resolves to `period_unresolved` (`exact_fy_q_required`) — filing-fetch never invents Q4 from a full-year request |
| `provider` | no | A source identifier such as `fmp` or `motley_fool`. Omit it to reuse any matching local original. ET owns acquisition availability. |
| `acquisition_limits` | for an exact-period fetch | same three ceilings as the filing, scoped to the transcript only |

- Language is taken as published — never translated.
- `max_cost_usd` of `"0.00"` forbids an incremental request fee. FMP exact
  fetch can use the existing subscription/API quota at zero incremental fee;
  ET checks its configured operation capability and the unchanged ceiling
  before HTTP. This neither buys a plan nor guarantees account entitlement.
  Missing credentials and actual account rejection remain named outcomes.
- FF asks ET for `--report-usage`. `provider_requests` counts actual HTTP
  requests and `provider_response_bytes` counts consumed response bytes when
  `provider_usage_complete` is true; unknown final usage stays null and is
  not automatically retried. Legacy `provider_calls` is an acquisition-attempt
  counter, not an authoritative HTTP count. Result content/SourceRef schemas
  are unchanged.
- Set optional `earnings_transcripts_tool` and `fmp_api_key_file` in the
  selected `config/company_wiki.json`. These are location metadata; keys stay
  in their original file. Absolute paths, paths relative to this config,
  `${USER_PROFILE}` and `${SKILL_ROOT}` are supported. Tool and key locations
  use one bounded config snapshot per transport. This works without per-run
  environment exports. Explicit tool/credential arguments and existing
  `EARNINGS_TRANSCRIPTS_TOOL` / `FMP_API_KEY_FILE` / `FMP_API_KEY` overrides retain
  precedence. Unconfigured or unavailable tools return a named, measured
  pre-HTTP zero result; the filing result remains available.

### Response (schema 2.0)

Success is one of:

```jsonc
{ "schema_version": "2.0", "status": "source_candidate",
  "filing": {"status": "source_candidate", "source_ref": {"schema_version": "2.0", "document_id": "…", "source_id": "…", "content_sha256": "…", "byte_size": 0, "mime_type": "…"},
             "byte_verification": "pending_verified_open", "…": "…"},
  "transcript": {"status": "…", "retryable": false},
  "calls": 0, "downloads": 0 }

{ "schema_version": "2.0", "status": "gap",
  "filing": {"status": "gap", "reason": "metadata_only_gap_plan", "gap_hash": "…", "download_events": 0},
  "transcript": {"status": "not_applicable", "reason": "filing_not_capture_ready", "retryable": false} }
```

The `source_ref` is a *candidate*: physical bytes are read later by
company-wiki's verified open, so `byte_verification` stays
`pending_verified_open` at this boundary. There is no `canonical_path` in a
v2 response.

`transcript.status` values: `not_requested`, `not_applicable`,
`period_unresolved`, `reused`, `unknown_publication`, `downloaded`,
`not_found`, `provider_unavailable`, `provider_timeout`, `upstream_error`,
`request_error`, `contract_pending`.

Errors use `status` = `request_error` / `config_error` / `identity_error` /
`not_found` / `upstream_error` / `catalog_locked` / `worker_paused` / `fatal`
with `filing.reason` carrying the reason.

### Request / response (schemas 1.2 and 1.1) — legacy

Unknown fields are rejected; `entity` + `security_id` are forbidden.
`1.2` adds `mode` and the optional `authorization` block (provider /
accessions / caps / expiry) used by the legacy close-gap path; `1.1` predates
both.

Success: `{schema_version:"1.1", status:"capture_ready", handle:{…}}`

Error: `{schema_version:"1.1", status:"<code>", error:"…", error_code:"<code>", retryable:bool}` (an `identity_error` for an ambiguous query also includes `candidates[]` and a `hint`)

| Status code | Meaning | Retryable |
|---|---|---|
| `capture_ready` | Filing found / reused | — |
| `request_error` | Invalid request (including an `allow_download` that contradicts `filing_intent`) | no |
| `config_error` | Config missing / invalid | no |
| `identity_error` | Ambiguous or inactive identity. When ambiguous, the response also carries `candidates[]` (`ticker` / `canonical_name` / `market` / `exchange`) and a `hint` — disambiguate by adding `market`/`exchange` or using a specific ticker in `company_query` | no |
| `not_found` | No matching filing | no |
| `upstream_error` | company-wiki subprocess failure (including deadline exhaustion or an oversized child body) | yes |
| `catalog_locked` | company-wiki catalog locked by another operation; auto-retried with backoff until the deadline | yes |
| `worker_paused` | legacy: a paused company-wiki worker blocked the download. Current company-wiki no longer emits it — the background worker routes were retired (`73de6be`) | yes |
| `fatal` | Unexpected error | no |

### Exit codes

| Code | Meaning |
|---|---|
| 0 | capture-ready, pathless candidate, or a structured `gap` |
| 2 | **every** structured error — `request_error`, `config_error`, `identity_error`, `not_found`, `upstream_error`, `catalog_locked`, `worker_paused`, `fatal` |
| 1 | only an unexpected, non-`FilingFetchError` exception |

## Historical financial statements (fetch_statements)

Fetch or reuse **historical statement values** (income statement / balance
sheet / cash flow) through company-wiki's statement providers. Markets:
`CN` (Sina public provider, A-share), `US` (SEC EDGAR XBRL companyfacts —
10-K/20-F annual-report facts) and `HK` (East Money HK F10 — SEHK-listed
issuers' consolidated statements). Zero cost, no API key, no LLM. Company
identity is resolved once inside company-wiki; the first request commits each
provider page as an immutable third-party dataset original and publishes
normalized versions, so a second identical request is served locally with
**zero HTTP**.

The US read face (`market=US`): one ordered slot row per statement concept
(`provider_field` = the XBRL tag the issuer actually used, e.g.
`RevenueFromContractWithCustomerExcludingAssessedTax` or, for IFRS filers,
`Revenue`), taxonomy `us-gaap` or `ifrs-full`, only annual-report facts
(`form` ∈ {10-K, 20-F}, `fp=FY`; amendments excluded); per period the
latest-filed entry wins so `source_ref` names the formal report carrying the
value. `period_kind` is `annual` for every US version (issuer fiscal calendars
vary — e.g. 06-30, 01-31, 02-28, 12-31). Depositary listings (ADR/ADS) bind to
the same issuer's 20-F through the same identity snapshot (ticker→CIK).

The HK read face (`market=HK`): rows carry the provider's standardized item
code and Chinese label (`provider_field` = e.g. `004001999` 营运收入,
`004027002` 每股基本盈利); committed originals are self-describing pages that
embed the provider response plus the report metadata (report type, currency,
accounting standard, fiscal-year end). `period_kind` comes from the provider's
own REPORT_TYPE (年报/中报/一季报/三季报), so issuer fiscal calendars are
preserved (e.g. 09988 annuals end 03-31 and stay `annual`); `period_start` is
recorded for income/cash-flow durations. Statement currency is the issuer's
presentation currency mapped to ISO 4217 (e.g. 人民币→CNY); per-share fields
carry unit evidence (`CNY/share`).

```bash
echo '{
  "schema_version": "financial-statements-request/1",
  "company_query": "中微公司",
  "market": "CN",
  "statements": ["income_statement", "balance_sheet", "cash_flow"],
  "report_types": ["annual", "semi_annual", "q1", "q3"],
  "period_end_from": "2016-01-01",
  "period_end_to": "2026-06-30",
  "knowledge_mode": "current_snapshot",
  "as_of_date": "2026-10-25",
  "intent": "fetch_if_missing",
  "acquisition_limits": {"max_bytes": 8000000, "timeout_seconds": 120, "max_cost_usd": "0.00"}
}' | python scripts/fetch_statements.py --config <company_wiki.json> --timeout-seconds 300
```

- `--request-file <path>` reads the request from a file instead of stdin;
  `--pretty` indents the response.
- `intent` defaults to `reuse_only` (zero network, no `acquisition_limits`
  needed). Explicit `fetch_if_missing` or `refresh` (explicit refresh of
  provider data) are bounded by the three `acquisition_limits` ceilings.
- `report_types` accepts `annual`, `semi_annual`, `q1`, `q3`, and the
  shorthand `"quarterly"` (expanded to `["q1", "q3"]`).
- `all_history: true` (instead of `period_end_from`) pages back to the
  provider's earliest period, still inside the same limits.

The response is one `financial-statements-response/1` JSON on stdout: a
`request` echo, one `company_identity`, an overall `status` and per-statement
`statements[]` entries. Each statement carries `status`, `provider`,
`knowledge_mode`, `point_in_time_quality`, `coverage` (advertised/observed
period counts, pages, first/last period, terminal reason), real `usage`
(`http_requests` / `response_bytes` / `cost_usd`) and `reports[]`. Each report
row has `provider_field`, `label`, exact decimal `value_decimal` (string),
`value_kind` (`numeric|null|empty|non_numeric|group` — null, empty and zero
are distinct), `unit`/`scale` (only where proven; otherwise `null`), and a
`json_pointer` back into the committed original, e.g.
`/result/data/report_list/20251231/data/7/item_value`. Each report's
`source_ref` + `source_locator` let any consumer re-verify a value against the
stored original bytes through company-wiki's public reader.

Status semantics: `complete` when every requested statement covers its range;
`partial` when any statement failed or a limit stopped pagination (one
statement failing never rolls back the others); `not_found` for an unresolved
company or a provider with no data (this endpoint currently returns **no data
for BSE tickers** — that is a named capability gap, not an error);
`unavailable` for provider/HTTP failures. Business statuses exit `0`;
`request_error`/`config_error` exit `2`.

`knowledge_mode` honesty: `current_snapshot` returns today's values for
historical period ends — the provider's `publish_date` may post-date the
period (e.g. a 2023-12-31 income statement published 2025-04-18), and that
verbatim provenance is preserved. `point_in_time` only serves versions with
capture evidence not later than `as_of_date`; anything else is reported as
`point_in_time_quality: "historical_asof_unverifiable"` instead of pretending
to be a past-as-of snapshot. Do not use freshly fetched history as
point-in-time evidence for backtests.

## Hard failure gates

- Unknown request fields are rejected (callers cannot silently depend on
  ineffective modifiers).
- An explicit `entity`/`security_id` without `company_query` is rejected —
  every request must go through verified-active identity.
- A v2 `fetch_if_missing` request without all three ceilings, or a malformed
  `acquisition_limits` block on `reuse_only`, is rejected.
- An `allow_download` argument that contradicts a v2 `filing_intent` is
  rejected instead of silently winning.
- A handle whose `canonical_path` escapes the `companies/` subtree, whose
  SHA-256 does not match the canonical file, whose URL is not HTTPS, or whose
  `published_date` is after the request `as_of_date` is rejected.
- The shared deadline is enforced on every subprocess; a child body above the
  byte ceiling fails closed.
- Unknown upstream response schemas, non-JSON stdout, or non-object responses
  fail closed.
- A company-wiki failure is reported by exit status and classified code only:
  the raw stderr body is consumed for classification and never echoed, because
  it routinely carries absolute paths and provider credentials.

## Owner / trust boundary

- **Identity, catalog lookup, market routing, download, dedup, and canonical
  write** are owned by `company-wiki`'s source catalog.
- **Cross-skill request, acquisition limits, upstream schema compatibility,
  and handle validation** are owned by `filing-fetch`.
- **Consumer-specific source/capture records** (e.g. revenue-forecast) are
  owned by the consuming skill — they call `filing-fetch` and convert the
  returned handle.

## Installing this skill

For Windows scheduled refresh, use the same configured Python interpreter for
the task and dependency setup. Run `python -m pip install -r
references/scheduled-refresh-requirements.txt` with that interpreter so the
configured IANA time zone and daylight-saving transitions are available. The
skill installer copies this manifest and does not install Python packages.

Run the installer from the canonical filing-fetch repository; `tools/` is
repository engineering code and is not copied into skill installations.
Choose exactly one action. A repeated `--file` selects only those package
files, and `--json` prints one machine-readable result:

```bash
python tools/sync_installs_b3.py --plan --json --file SKILL.md --file scripts/fetch_filing.py --file src/filing_fetch/transport/filing_contracts.py
python tools/sync_installs_b3.py --install --json --file SKILL.md --file scripts/fetch_filing.py --file src/filing_fetch/transport/filing_contracts.py
python tools/sync_installs_b3.py --check --json --file SKILL.md --file scripts/fetch_filing.py --file src/filing_fetch/transport/filing_contracts.py
```

The three-file commands above illustrate a delta on an otherwise current
installation. When upgrading an older or incomplete copy, use `--plan` and
`--install` without `--file`, or explicitly include the changed files and
their runtime imports. A selected scope is never silently expanded by the
tool. Check the actual installed entry point after the update.

Repeat `--dest DIR` to supply a parent directory holding `filing-fetch/`;
the defaults are the `.agents/.claude/.codex` skill parents. Aliases are
coalesced into one physical target. `--plan` and `--check` never create a
directory or write files; a missing installation is reported as drift.
Without `--file`, `--install` initializes or updates the package-owned
runtime surface (`src/`, `scripts/`, `references/`, `SKILL.md`, `CHANGELOG.md`).
The public config template initializes only a missing configuration.
Existing configuration, credentials, `.env`, output, caches and unknown
files are preserved; no installed-tree cleanup is performed.

Only differing files are atomically replaced. Source changes or target
conflicts produce accurate `written/not_written/conflicts` facts and a
nonzero exit; partial completion is not described as rollback. Repeating
the command repairs the remaining differences without rewriting matching
files. The pre-push check only reports drift; it never installs or requires
all installed copies to match before code can be pushed.

## Notes

- **Read-only reuse is config-driven (ADR-008 Strategy B)**: any root kind
  listed in company-wiki's `reusable_root_kinds` (`source_catalog.yaml`)
  serves its already-indexed documents directly — e.g. `dayu_portfolio`
  reuses filings dayu already downloaded, zero download.  Adding a root =
  one line in company-wiki's `source_catalog.yaml`, no code and no
  filing-fetch config change (FC-501/FC-1202: the RootPolicySnapshot is the
  single policy source; filing-fetch's `config/company_wiki.json` only
  locates the company-wiki root).
- **Worker pause-around is retired.** filing-fetch keeps neither the
  `PausedWorkerScope` orchestration nor pause refcount/owner files; it makes
  zero `worker-status`/`worker-pause`/`worker-resume` calls. company-wiki
  retired those routes (`73de6be`) and its `ensure --allow-download` never
  consults worker state. A paused background worker neither blocks nor fails
  a download. The legacy `--no-pause-worker`, `--worker-graceful-timeout-seconds`,
  and `--worker-resume-wait-seconds` CLI flags and corresponding Python kwargs
  have been removed and are rejected as unknown arguments.
- `worker_paused` can still surface as an upstream-reported taxonomy code from
  an older company-wiki; it is passed through honestly (retryable) and never
  auto-retried.
- An ambiguous **identity** (multiple candidate securities, e.g. dual-class
  tickers GOOGL/GOOG) never auto-picks; the response lists `candidates[]` —
  refine `company_query` to a specific ticker or add `market`/`exchange`, then
  re-run. An ambiguous **filing** (one identity, several documents) is resolved
  with `fiscal_year` / `form_type`.
- `--debug` adds a `debug_trace` to a `not_found` error response: the
  per-candidate exclusion reasons (entity-gate count, identity / year / form /
  capture steps) from company-wiki's resolve step, so a miss explains itself.
- Consuming skills convert the returned handle into their own capture schema
  (e.g., revenue-forecast builds its revenue source record from it).
- Language: Python; request: JSON stdin or `--request-file`; response: JSON stdout.
- **Indexed ≠ verified**: indexing alone does not establish source identity,
  period, information date or intact bytes. CWP evaluates current source
  eligibility. A v2 miss may reconcile metadata for an intact existing original;
  withdrawn, damaged or ambiguous sources remain named gaps. Registered roots
  configure storage lookup, not a separate per-document permission. The consumer
  opens the returned SourceRef through CWP's public verified reader.
- **exact vs latest**: an `exact` resolve matches identity+kind+period
  deterministically; `latest_as_of` picks the most recent published
  handle not after `as_of_date` (ties broken by provider_document_id,
  never file mtime).  These are distinct resolution modes — a latest
  match is never presented as an exact one.
- **Artifact invalidation**: derived artifacts (normalized/summary) are
  reusable only when their source hash and producer binding still match
  the original document; a changed producer or document hash invalidates
  only the dependent roles and schedules a minimal recompute — the
  original bytes are never rewritten by a reuse path.
- **Historical probe evidence**: data-lake audit receipts WU-1303/902/1304
  record the evidence limits of those past runs. Preserve those records; they do
  not require a new canary or observation window before an authorized task.
  Current reuse follows CWP's source eligibility and public reader. Validation
  probes use owned fixtures and leave existing originals unchanged.

## One acquisition transaction (G2-12)

`latest_as_of` consults bounded provider metadata once; it does not guess a
fiscal year. With download intent the unique current candidate is fetched,
verified and imported in the same CWP transaction. A second identical request
rechecks metadata and reuses the registered source with zero fetch. An honest
provider-unavailable/incomplete/ambiguous GAP is returned without a second call.

On a legacy 1.2 acquisition, provider, accessions and byte/item ceilings in
`authorization` narrow the actual request. Archived receipt metadata does
not affect local reads. The 2.0 request and job identity use the current
filing intent, target and acquisition limits. Replaying the same job with a
copied receipt returns its existing job ID.

An explicit companion `provider` takes precedence on a download. When the
caller omits it, the deployment can set `transcript_provider`. The historical
acquisition default is `fmp`. Local reuse with no provider constraint checks
all locally registered sources. Only the FMP process receives its configured
credential. HTML transcript publication dates and FMP call/publication dates
follow their respective source contracts.
The earnings-transcripts companion remains original-language, explicit FY/Q,
separately bounded and imported/verified by CWP; no translation or Dayu changes.
