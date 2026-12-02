# FF-G02 · Independent Review Receipt (re-run)

- Card: `FF-G02` (`docs/plans/ecosystem-quality-audit-2026-11-27/harness_lanes/g8-ff-candidate-diagnostics.md`)
- Reviewed source: **`75311ce`** (frozen worktree `C:/Temp/s6a/ff-r07`, branch `codex/s6-p3-r07-ff-remediation`)
- Evidence commit: `618bcc2` (docs/handoff only)
- Baseline: `2a536b13040622f25849148cdef84e042cb545b5`
- Reviewer: independent agent (did not write the code), re-run after the previous attempt was aborted by an account quota error
- Date: 2026-12-02
- Verdict: **PASS_WITH_FINDINGS** (no code defects; 2 observations, one on handoff accuracy, one pre-existing and out of card scope)

## 1. What I read

- The card and the gate ledger row (`p3-runtime-gate-relaxation.md` line 101: FF-G02 = REMOVE, "删 5 条上限、闭集合与 6 值枚举，开放透传全部诊断候选，单条畸形降为 warning").
- The full diff `git -C C:/Temp/s6a/ff-r07 show 75311ce`: exactly 4 files (`scripts/ff_source_candidate.py`, `scripts/filing_fetch/domain/operations.py`, `tests/test_ff1_envelope_candidates.py`, new `tests/test_ff_g02_candidate_diagnostics.py`). Nothing outside the card's ownership is touched; `git show 618bcc2 --name-only` shows only the handoff directory.
- The handoff (`handoff.md`, `handoff.json`) and all three evidence files, plus the windowless receipts in `C:/Temp/s6a/ff-g02-e2e/receipts/` (pytest-focused-windowless.json: 122 passed, exit 0, empty stderr — matches my own run; git-commit receipts show the pre-commit ruff/mypy/host-assumption gates ran).
- The four frozen files' SHA-256 recomputed: all four match `handoff.json` exactly (`ae84c387…`, `fcb02a21…`, `b2968153…`, `e5109290…`). `git diff 75311ce HEAD` touches only the 5 handoff/evidence docs, so the reviewed files are byte-identical to 75311ce.
- The diagnostic channel: `FilingFetchError.debug_trace` (`scripts/ff_errors.py:25,49`), surfaced by the v1 `--debug` CLI error response (`scripts/filing_fetch/cli/short_filing.py:220-221`, help text at line 89 is literally "include the per-candidate exclusion trace in the error response"), the same channel the resolve step already uses (`scripts/filing_fetch/usecases/resolve.py:315`). The handoff's description of this channel is accurate. Neither the v2 envelope nor the ff-job view grew a `debug_trace` key (asserted by my probes).

## 2. Commands I ran (all exit codes observed)

| # | Command | Exit | Result |
|---|---|---|---|
| 1 | `cd /c/Temp/s6a/ff-r07 && /c/Miniconda/python -B -m pytest -q tests/test_ff1_envelope_candidates.py tests/test_ff_g02_candidate_diagnostics.py` | 0 | 122 passed |
| 2 | same two files individually | 0 / 0 | 84 passed / 38 passed (matches handoff) |
| 3 | `/c/Miniconda/python -m ruff check scripts/ff_source_candidate.py scripts/filing_fetch/domain/operations.py tests/test_ff1_envelope_candidates.py tests/test_ff_g02_candidate_diagnostics.py` | 0 | All checks passed |
| 4 | `/c/Miniconda/python -m mypy scripts/ff_source_candidate.py scripts/filing_fetch/domain/operations.py` | 0 | no issues in 2 files |
| 5 | `/c/Miniconda/python -m mypy scripts/filing_fetch` | 0 | no issues in 39 files |
| 6 | `git grep -n "CANDIDATE_DETAIL_LIMIT" -- scripts/` | 1 (no match) | 0 hits; repo-wide the only hits are the handoff docs describing the removed symbol; `scripts/` and `tests/` are clean |
| 7 | `git diff 2a536b1 75311ce -- scripts/ff_v2_envelope.py scripts/ff_job_contracts.py scripts/filing_fetch/cli/short_filing.py scripts/filing_fetch/domain/identity.py` | 0 | empty diff — public DTO shape unchanged |
| 8 | my own probe suite (below) | 0 | 57/57 checks passed at 75311ce |
| 9 | baseline behaviour probe (old APIs only) | 0 | baseline rejects 6/12/new-reason/one-broken with `upstream_error`/`invalid_producer_schema`, 0 candidates; projection dropped the whole block on one bad record |
| 10 | committed `tests/test_ff_g02_candidate_diagnostics.py` copied into a throwaway detached baseline worktree (`git worktree add --detach C:/Temp/s6a/ff-g02-review2/baseline-wt 2a536b1`) and run there | 1 | **19 failed / 19 passed** — exactly the claimed split: 12 read-side + 7 public-face inversions red; all retained negatives green (incl. the CLI test, which stubs above the read side) |
| 11 | E2E implementation: `cd C:/Temp/s6a/ff-g02-review2/e2e && /c/Miniconda/python -B run_review_e2e.py C:/Temp/s6a/ff-r07/scripts/fetch_filing.py impl-evidence.json` (real CLI `fetch_filing.py --request-file request.json --config company_wiki.json --jobs-dir jobs`, CWP subprocess replaced by my copy of the stub) | 0 | see §3 |
| 12 | E2E baseline: same runner, same stub, same request against `baseline-wt/scripts/fetch_filing.py` | 0 | see §3 |
| 13 | `pytest -q tests/ -k "candidate or operation or envelope or job" --timeout=600` | 1 | **470 passed, 1 failed, 1 skipped** — the one failure is `tests/test_e2e_isolated_wiki.py::test_e2e_reuse_does_not_call_busy_catalog_write_operations`, a member of the known environmental COMPANY_WIKI_REPO failure set, present identically at the baseline |
| 14 | five-file comparison (`tests/test_e2e_isolated_wiki.py tests/test_fc1307a_host_assumption_gate.py tests/test_fetch_filing.py tests/test_w20_replay_return_r2.py tests/test_fc803_minimal_download.py`) at baseline worktree and at implementation | 1 / 1 | baseline: 13 failed / 124 passed / 11 errors; implementation: 13 failed / 124 passed / 11 errors; **FAILED/ERROR name sets byte-identical (diff empty)** — the handoff's `pre-existing-failure-comparison.json` claim verified |

Environment: plain headless Git Bash shell runs (no new console window); `/c/Miniconda/python -B` throughout. The card's pinned launcher `p3-win-private-tree-v2.ps1` was not used (needs PowerShell 7, absent on this host); no windowed run was needed.

## 3. My own discriminating probes (not the author's tests)

Suite: `evidence-reviewer/probe_ff_g02.py` (kept with this receipt), imports the frozen modules via `sys.path`. 57/57 passed at 75311ce. Highlights beyond the committed tests:

- Counts 1/5/6/12/40 (and a 42-list with breaks at 0/20/41): every record published, producer order kept, `code == "ambiguous"`, `debug_trace is None` on clean lists.
- New `exclusion_reason` and new `publication_status` values (also together): published verbatim, status unchanged.
- Extension field (including a credential-like unknown key): record survives, key absent from the public copy.
- Isolation matrix, each broken record placed at index 1 of 3 (survivors keep positions, ordinal names the producer index): bad sha, negative `byte_size`, bool `byte_size`, float `byte_size`, float `fiscal_year`, bool `fiscal_year`, non-URN `document_id`, uppercase-hex document_id, empty title, padded title, None `exclusion_reason`, non-dict string/int, `path`/`bundle`/`root` keys, nested physical (`{"note": {"path": …}}`), missing field, only-unrecognized-field, only-credential-field. Category strings observed: `invalid:<field>`, `not_an_object`, `physical_location`, `missing:<field>`, `unrecognized_fields`. No producer value ever appears in a trace (asserted per case).
- Interleaved breaks: survivors keep producer order; ordinals are producer positions.
- All-broken list: stays `ambiguous`, publishes no fabricated empty block, names every ordinal.
- Top-level fail-closed: candidates on `completed`/`gap`/`unavailable`/`blocked` → `upstream_error`/`invalid_producer_schema`; `candidates` a dict or a string; broken top-level status; broken `operation_schema_version`; 7 malformed `reason` tokens (including non-strings) → `upstream_error`; cross-identity list → `identity_error`.
- Faces: v2 `error_envelope` carries 12 in order with the ambiguous hint; unsafe records isolated, nothing unsafe published; nothing projectable → no candidates block (no empty fabrication). `error_view_from_exception` carries all 12. Stored job error with one junk record keeps the two readable ones; a stored error whose candidates are entirely unprojectable stays **fatal** (`FFJobError "stored error candidates are invalid"`); a physical location inside a stored error stays fatal via the pre-existing whole-block guard. Legacy `failed_legacy_operation` face publishes survivors + the isolation trace.
- v1 CLI face, in-process through `fetch_filing.main(["--debug"])`: stdout carries the full candidate list AND `debug_trace` (`candidate[11]: invalid:content_sha256`), rc 2, calls/downloads 0 — the existing diagnostic channel works end to end. Neither public face carries `debug_trace` (DTO unchanged).
- Privacy sweep: path value, credential marker and unknown-field value absent from exception, v2 envelope and job view simultaneously.

## 4. Public entry point, end to end (isolated root `C:/Temp/s6a/ff-g02-review2/e2e`)

Stub = my copy of `C:/Temp/s6a/ff-g02-e2e/cwp_stub.py` (extended with a mid-list broken-record variant), config points `cwd` and the catalog command at my own directory. Request = v2 `reuse_only`, `mode=latest_as_of`, no `fiscal_year`, `acquisition_limits` with `max_bytes=1048576`, `timeout_seconds=30`, `max_cost_usd="0"` (same as the author's).

Implementation (`75311ce`), observed:

- `ensure` really hit: stub log shows `["identify", "ensure"]`; ensure argv = `ensure --entity "Fixture Co" --document-kind semi_annual_report --as-of-date 2026-10-21 --market HK --security-id HK:0001 --identity-scope listing --issuer-link-id issuer-link-v1:aa…a --mode latest_as_of --max-download-bytes 1048576 --max-download-seconds 30 --max-download-cost-usd 0 --source-ref-v2`. **No `--allow-download`** → fee 0. `calls=2`, `downloads=0`, stderr empty, exit code 2 (the standing ambiguous convention; business content asserted).
- 5 records → `ambiguous`, 5, order and fields intact. 12 records → `ambiguous`, 12, ids `…0001 → …000c` in producer order. 2 records with a trailing `new_publication_cycle` + `future_public_hint` → `ambiguous`, 2, new reason readable, extension field absent from stdout. 12 with the trailing extension → `ambiguous`, 12. 12 with the last record broken (`content_sha256: "not-hex"`) → `ambiguous`, 11. 12 with record index 5 broken → `ambiguous`, 11, exactly `…0006` missing, others in order. No candidates → `ambiguous`, no candidates block, no hint. `not_found` with 3 candidates → `not_found`, 3, no hint.
- Baseline (same stub, same request, throwaway detached worktree, removed afterwards): 5 records → `ambiguous`/5; 12 records / new reason / one broken (last or middle) → **`upstream_error` ("company-wiki operation candidates are invalid" = the `invalid_producer_schema` branch), 0 candidates**. The card's before column reproduced exactly.

## 5. Old-test mapping review

`evidence/old-test-mapping.md` checked against the baseline file (read at `2a536b1`):

- Inversion 1 (`test_more_than_five_candidates_fail_closed`) — justified by the ledger row ("删 5 条上限"); replacement `test_more_than_five_candidates_are_all_read` + count sweep is discriminating (red at 6/12/40 in the baseline run, step 10).
- Inversion 2 (the two closed-vocabulary params `published_date_mismatch` / `pending`) — justified ("删闭集合与 6 值枚举"); replacements assert the values are readable verbatim and the extension key is projected out. The other 19 shape params were kept, converted from whole-reply rejection to per-record isolation, each asserting the exact category — all red at baseline, all green at the implementation.
- Inversion 3 (projection "one bad record kills the block", incl. the `[{"ticker": …}, {"bundle": …}]` param) — justified by the card ("不会泄露或清空无关项"); replacements keep the safe record and drop the unsafe one, proven red at baseline.
- Retained negatives (candidates on completed/gap/unavailable/blocked, non-list candidates, bad reason tokens, broken status, cross-identity, stored-error fatal guards, physical/credential non-leak) all present and green at both commits. No assertion was weakened into something that cannot fail: every replacement failed at the baseline (step 10).

## 6. Findings

1. **OBSERVATION (handoff accuracy, not a code defect)** — `docs/plans/s6-p3-07-filing-usecase/review/p3-r07/ff-g02/handoff.json` line 4 says `"status": "IMPLEMENTED_REVIEWED_AWAITING_ROOT_MERGE"`, while line 123 of the same file says `"independent_review.verdict": "PENDING_BLOCKED_BY_ACCOUNT_QUOTA"` — the independent review had not run when `618bcc2` was committed, so the top-level status overstated the lane state (handoff.md §九, by contrast, describes the abort honestly). Demonstrated by reading both fields and by the absence of any receipt in the tree at that commit. Remedy for the author: set the status to reflect "implemented, independent review received" only now that this receipt exists, and update §九 with the review outcome.
2. **OBSERVATION (pre-existing, outside this card's scope; no action required for FF-G02)** — the identity path attaches the producer's candidate list to the exception raw (`scripts/filing_fetch/domain/identity.py:25-31`), and the shared projection `projected_error_candidates` filters by key, so a non-physical credential-like value nested INSIDE a recognized key's value would be projected (e.g. `{"ticker": {"api_key": "k"}}` → published). I demonstrated this produces the same output at the baseline and at `75311ce` — it is not a regression of this commit. On the operation path this card owns, every surviving record is field-shape-validated before publication, so nested values cannot occur there. Flagging for whoever owns the identity lane.
3. No defects found in the reviewed behaviour: read side, isolation diagnostics, privacy projection, fail-closed set, both public faces, the stored-error fatal guards, scope, DTO shape and static checks all match the card and the ledger row.

## 7. Temp-directory restoration

- The throwaway detached baseline worktree `C:/Temp/s6a/ff-g02-review2/baseline-wt` was removed with `git worktree remove --force` and is no longer registered.
- My scratch root `C:/Temp/s6a/ff-g02-review2` (probes, e2e root, baseline worktree) was removed after the key evidence was copied into `evidence-reviewer/` next to this receipt.
- The untracked `.ff_jobs/` directory that my pytest runs created inside `C:/Temp/s6a/ff-r07` was deleted; `git -C C:/Temp/s6a/ff-r07 status --short` is clean afterwards.
- Nothing was pushed; no branch or commit was created or modified. The parallel acceptance worktree `C:/Temp/s6a/ff-g02-root` was not touched.
