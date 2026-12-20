"""Offline manual FF -> ET -> CWP matrix. Exit 0 requires complete measured proof."""
from __future__ import annotations
import argparse
import copy
import json
import logging
import os
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Iterator

HERE = Path(__file__).resolve().parent
from matrix_context import (  # noqa: E402
    Context, ProductionGuard, CASE_TIMEOUT, BATCH_DEADLINE, PROOF_RESERVE_SECONDS,
)
from runtime import (  # noqa: E402
    Deadline, DeadlineExceeded, OwnedAttempt, guard_events, redact_text, run_process,
)
from matrix_cases import seed_all  # noqa: E402
import case_registry  # noqa: E402
from case_specs import case_specs as _base_case_specs  # noqa: E402
import case_selection  # noqa: E402
import case_scheduling  # noqa: E402
from measurement import (  # noqa: E402
    PhaseTimer, merge_launch_reports, launch_report, cache_stats,
)
from report import CaseResult, Dependency, build_report, emit, sha256_bytes, sha256_file, SCHEMA  # noqa: E402
from matrix_outcome import source_ref  # noqa: E402
import oracle as oracle_mod  # noqa: E402

_LOGGER = logging.getLogger("filing_fetch.offline_matrix.cli_main")

# Measured need (three timed full batches: 159.5/173.6/171.2s sequential) allows
# at most two concurrent workers; each group owns an independent Context/wiki/
# proxy/counters and a whole download->reuse case chain runs in one group.
WORKERS = 2


def _module_record(root: Path, relpath: str) -> dict[str, Any]:
    path = root / relpath
    return {"path":relpath, "file":str(path), "sha256":sha256_file(path) if path.is_file() else None}


class DependencyRecord(Dependency):
    """Dependency with truthful provenance fields.

    ``report.py`` is read-only tooling; the W07 provenance fields (git toplevel
    ownership vs the fixed manifest source commit) are attached here instead.
    """

    def __init__(self, repository: str, root: str, head: str, modules: list | None = None,
                 *, head_origin: str = "unknown", source_commit: str | None = None):
        super().__init__(repository=repository, root=root, head=head, modules=modules or [])
        self.head_origin = head_origin
        self.source_commit = source_commit

    def to_dict(self) -> dict[str, Any]:
        data = super().to_dict()
        data["head_origin"] = self.head_origin
        data["source_commit"] = self.source_commit
        return data


def _manifest_source_commits(ff_root: Path) -> dict[str, str | None]:
    """Fixed source commits from this package's dependency manifest (reporting only)."""
    path = ff_root / ".planning" / "w07-ff-matrix-efficiency" / "input" / "dependency-manifest.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {}
    return {name: (row or {}).get("commit") for name, row in (data.get("dependencies") or {}).items()}


def _dependency(repository: str, root: Path, modules: list[dict], *, env=None, deadline=None,
                cwd=None, source_commit: str | None = None) -> Dependency:
    """Record git provenance truthfully.

    A code-only snapshot nested inside another worktree has no git identity of
    its own: ``git -C`` would walk up and report the PARENT worktree HEAD. Only
    report a HEAD when the git toplevel equals the supplied root; otherwise
    ``head`` stays unknown and the fixed manifest ``source_commit`` is the
    provenance record. This is report truthfulness, not a new identity gate.
    """
    head, origin = "unknown", "unknown"
    try:
        proc = run_process(["git", "-C", str(root), "rev-parse", "--show-toplevel"],
                           env=env or {}, cwd=cwd or HERE, deadline=deadline or Deadline(5))
        if proc.returncode == 0:
            toplevel = Path(proc.stdout.decode("utf-8").strip()).resolve()
            if toplevel == root.resolve():
                origin = "git_toplevel_match"
                head_proc = run_process(["git", "-C", str(root), "rev-parse", "HEAD"],
                                        env=env or {}, cwd=cwd or HERE, deadline=deadline or Deadline(5))
                head = head_proc.stdout.decode("utf-8").strip() if head_proc.returncode == 0 else "unknown"
            else:
                head, origin = "unknown", "unknown_nested_snapshot"
    except Exception as exc:
        _LOGGER.debug("git provenance probe skipped for %s: %s", repository, type(exc).__name__, exc_info=True)
    return DependencyRecord(repository=repository, root=str(root), head=head, modules=modules,
                            head_origin=origin, source_commit=source_commit)


def _verify_binding(cwp_src: Path, et_root: Path, env: dict[str, str], *, deadline=None, cwd=None) -> dict:
    script = '''import hashlib, json
from importlib.util import find_spec
from pathlib import Path
def record(name):
    origin = Path(find_spec(name).origin)
    return {"file": str(origin), "sha256": hashlib.sha256(origin.read_bytes()).hexdigest()}
print(json.dumps({name: record(name) for name in ("company_wiki", "transcript_tool")}))'''
    try:
        proc = run_process([sys.executable, "-c", script], env=env, cwd=cwd or HERE,
                           deadline=deadline or Deadline(30))
        if proc.returncode != 0:
            err_msg = redact_text(proc.stderr.decode("utf-8", "replace").strip())
            return {"verified": False, "error": f"binding rc={proc.returncode}: {err_msg}"}
        data = json.loads(proc.stdout.decode("utf-8").strip().splitlines()[-1])
        expected = {"company_wiki":cwp_src / "company_wiki/__init__.py", "transcript_tool":et_root / "transcript_tool.py"}
        data["verified"] = proc.returncode == 0 and all(
            Path(data[k]["file"]).resolve() == v.resolve() and data[k]["sha256"] == sha256_file(v)
            for k, v in expected.items())
        return data
    except Exception as exc:
        _LOGGER.debug("binding verification failed: %s", type(exc).__name__, exc_info=True)
        return {"verified": False, "error": redact_text(f"{type(exc).__name__}: {exc}")}


def _case_registry() -> list[tuple[str, Callable[[Context], CaseResult]]]:
    return [(spec.id, spec.execute) for spec in _base_case_specs()]


def _resolve_case_spec(cid: str):
    """Spec lookup across the base authority and supplemental suites."""
    return case_registry.resolve_spec(cid)


def _case_cost_estimates(registry: list[tuple[str, Callable[[Context], CaseResult]]] | None = None) -> dict[str, float]:
    """Per-case cost estimate consumed by the scheduling owner.

    The matrix must be reproducible from its fixed inputs, so no historical
    timing file is read here: a stale machine-specific timing table would be a
    hidden input. The shipped estimate is therefore the frozen static one
    (CaseSpec run count), which the retained 41/41 table shows is a real but
    modest improvement over position round-robin (74.008s vs 75.531s against a
    67.666s perfect-balance bound) - a coarse proxy, not near-optimal scheduling.

    ``case_scheduling.static_cost`` accepts a ``cost_of`` hook so a caller that
    already holds measured per-case seconds can schedule on them and reach the
    bound. The runner does not do that implicitly, because doing so would make
    a batch depend on a prior run's timing.
    """
    entries = registry if registry is not None else _case_registry()
    return case_scheduling.static_cost(
        [(index, (cid, runner)) for index, (cid, runner) in enumerate(entries)])


def _fresh_proofs(ctx: Context) -> dict:
    refs = []
    for traces in ctx.traces.values():
        for trace in traces:
            for key in ("filing", "transcript"):
                ref = source_ref((trace.get("response", {}).get(key) or {}).get("source_ref"))
                if ref:
                    refs.append(ref)
    proc = run_process([sys.executable, str(HERE / "source_proofs.py")],
                       input=json.dumps({"wiki": str(ctx.env.wiki), "refs": refs,
                                         "deadline_end": ctx.batch_deadline.end}).encode("utf-8"),
                       env=ctx.child_env(), cwd=ctx.scratch, deadline=ctx.batch_deadline)
    prefix = getattr(ctx, "artifact_prefix", "")
    path = ctx.artifacts / f"{prefix}fresh-source-proofs.json"
    path.write_bytes(proc.stdout)
    (ctx.artifacts / f"{prefix}fresh-source-proofs.stderr.txt").write_bytes(proc.stderr)
    if proc.returncode != 0:
        raise RuntimeError(f"fresh verified reader failed: {proc.stderr.decode('utf-8', errors='replace')[:1000]}")
    return json.loads(proc.stdout)


def _merge_source_proofs(target: dict, part: dict, group: str) -> None:
    """Retain every owned wiki proof; a later group cannot hide an earlier failure.

    Legacy oracle consumes a flat document-ID map. Its projection is conservative
    for collisions: every group's proof must verify and agree on the byte/version
    facts. Full unmodified worker proof records remain available alongside it.
    """
    groups = target.setdefault("worker_groups", {})
    if group in groups:
        raise ValueError(f"duplicate worker proof group: {group}")
    groups[group] = part
    if part.get("schema_version") is not None:
        target.setdefault("schema_version", part["schema_version"])
    merged = target.setdefault("proofs", {})
    for key, row in (part.get("proofs") or {}).items():
        previous = merged.get(key)
        if previous is None:
            merged[key] = dict(row)
        else:
            facts = ("content_sha256", "byte_size", "source_versions",
                     "physical_originals", "document_kind", "original_language_content_sha256")
            agrees = all(previous.get(f) == row.get(f) for f in facts)
            combined = dict(previous)
            combined["verified"] = previous.get("verified") is True and row.get("verified") is True and agrees
            combined["worker_collision"] = True
            if not combined["verified"]:
                combined["error"] = "worker proof collision includes a failed or incompatible verification"
            merged[key] = combined
    if "catalog_snapshot" in part:  # Retain legacy evidence when replaying V1 test receipts.
        target.setdefault("catalog_snapshot", []).extend(part["catalog_snapshot"])


def _seed_context(ctx: Context, case_ids: list[str]) -> None:
    ctx.seed_cases = case_ids
    phases = getattr(ctx, "phases", None)
    if phases is None:
        seed_all(ctx)
    else:
        with phases.span("seed"):
            seed_all(ctx)


def _fixture_contexts(groups: list[Context]) -> Iterator[Context]:
    for parent in groups:
        yield parent
        yield from getattr(parent, "isolated_contexts", ())


def run_case_group(ctx: Context, entries: list[tuple[int, tuple[str, Callable]]],
                   deadline: Deadline) -> tuple[list[tuple[int, CaseResult]], str | None]:
    """One concurrent worker group: own wiki/seeds/proxy/counters.

    The absolute batch deadline is shared and never reset; every download ->
    reuse case chain stays whole inside one group; the final fresh source proof
    runs only after all groups joined (by the caller).
    """
    done: list[tuple[int, CaseResult]] = []
    stop_reason = None
    cases = [(pos, cid, runner, _resolve_case_spec(cid)) for pos, (cid, runner) in entries]
    _seed_context(ctx, [cid for _, cid, _, spec in cases
                        if not getattr(spec, "isolated_catalog", False)])
    for pos, cid, runner, spec in cases:
        # The final fresh source proof is mandatory: case work may not spend
        # the reserved tail of the unchanged single batch deadline.
        if time.monotonic() >= deadline.end - PROOF_RESERVE_SECONDS:
            stop_reason = (
                f"final-proof reserve preserved ({PROOF_RESERVE_SECONDS}s of the single "
                "batch deadline); remaining cases kept NOT_RUN instead of starving the proof")
            break
        case_start = time.monotonic()
        case_ctx = ctx
        try:
            ctx.begin_case()
            if getattr(spec, "isolated_catalog", False):
                case_ctx = ctx.isolate_case(cid, pos)
                _seed_context(case_ctx, [cid])
                case_ctx.deadline.remaining()
            case_ctx.active_case_spec = spec
            result = runner(case_ctx)
            errors = spec.metadata_errors(result.to_dict())
            if errors:
                raise ValueError("case runner contract drift: " + "; ".join(errors))
        except DeadlineExceeded as exc:
            result = CaseResult(id=cid, title=cid, declared_layer="unknown", result="PARTIAL", actual={"error": redact_text(str(exc))})
        except Exception as exc:
            _LOGGER.debug("matrix case %s failed: %s", cid, type(exc).__name__, exc_info=True)
            result = CaseResult(id=cid, title=cid, declared_layer="unknown", result="FAIL", actual={"error": redact_text(f"{type(exc).__name__}: {exc}")})
        result.declared_layer, result.scope, result.expected = spec.declared_layer, spec.scope, spec.expected()
        elapsed = time.monotonic() - case_start
        result.actual["elapsed_seconds"] = round(elapsed, 4)
        result.actual["runs"] = case_ctx.traces.get(cid, [])
        traces = result.actual["runs"]
        result.provider_counters["fixture_requests"] = sum(t["fixture_requests"] for t in traces)
        if result.expected.get("run_twice"):
            result.provider_counters["run2_fixture_requests"] = traces[1]["fixture_requests"] if len(traces) >= 2 else None
        if elapsed > CASE_TIMEOUT:
            result.result = "PARTIAL"
            result.diagnostics.append("absolute case deadline exceeded; no PASS")
        done.append((pos, result))
        if time.monotonic() >= deadline.end:
            # The batch's absolute end (not the reserve) was reached. Record the
            # cause instead of silently truncating: an unnamed stop is exactly
            # the tail-starvation blind spot this card closes. The remaining
            # cases stay NOT_RUN in the report with this reason.
            stop_reason = stop_reason or (
                "absolute batch deadline reached (single 180s window, never renewed); "
                "remaining cases kept NOT_RUN with their real denominator")
            break
    return done, stop_reason


REPLAY_SCHEMA = "ff-matrix-evidence-replay/1"


def _replay_fail(message: str) -> int:
    print(f"replay error: {message}", file=sys.stderr)
    return 2


def _replay_main(argv: list[str]) -> int:
    """Public retained-evidence replay entry (see README "replay").

    Only the preserved bytes are read and judged by the unchanged native oracle;
    no Context/seed/provider/CWP/ET/fresh-reader work is started. Exit 0 only
    when the retained matrix itself was a complete PASS with a clean recorded
    oracle AND the current native audit is clean over the chosen root; a replay
    that merely reads correctly exits 1, and input/output mistakes exit 2.
    """
    parser = argparse.ArgumentParser(prog="w06-offline-contract-matrix replay")
    parser.add_argument("--report", type=Path, required=True,
                        help="original ff-et-cwp-offline-matrix/1 report; never modified")
    parser.add_argument("--evidence-root", type=Path, required=True,
                        help="root holding the retained relative request/response/fixture/receipt refs")
    parser.add_argument("--output", type=Path, required=True,
                        help="explicit new path for the small replay record; must not pre-exist")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse prints its own usage; never a traceback
        return 0 if not exc.code else 2
    try:
        return _replay(args.report, args.evidence_root, args.output)
    except Exception as exc:
        # A transport/IO fault is an explicit input/output diagnostic, never
        # disguised as a business verdict.
        _LOGGER.debug("matrix replay failed: %s", type(exc).__name__, exc_info=True)
        return _replay_fail(redact_text(f"{type(exc).__name__}: {exc}"))


def _replay(report_arg: Path, root_arg: Path, output_arg: Path) -> int:
    report_path, root = report_arg.expanduser().resolve(), root_arg.expanduser().resolve()
    output = output_arg.expanduser().resolve()
    if not report_path.is_file():
        return _replay_fail(f"report file not found: {report_path}")
    if output == report_path:
        return _replay_fail("output must differ from the input report; the original is never rewritten")
    if output.exists():
        return _replay_fail(f"output already exists; refusing to overwrite: {output}")
    if output == root or output.is_relative_to(root):
        return _replay_fail("output must be an explicit path outside the evidence root")
    if not root.is_dir():
        return _replay_fail(f"evidence root is not a directory: {root}")
    try:
        raw = report_path.read_bytes()
        report = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        _LOGGER.debug("matrix replay report read failed: %s", type(exc).__name__, exc_info=True)
        return _replay_fail(redact_text(f"report is not valid UTF-8 JSON: {type(exc).__name__}: {exc}"))
    if not isinstance(report, dict) or report.get("schema_version") != SCHEMA:
        found = report.get("schema_version") if isinstance(report, dict) else type(report).__name__
        return _replay_fail(f"unknown report schema: {found}")
    findings = oracle_mod.audit(report, evidence_root=root)
    cases = report.get("cases") or []
    recorded = report.get("oracle")
    complete_matrix = sorted(c.get("id") for c in cases) == sorted(s.id for s in _base_case_specs())
    counts = {kind: sum(1 for c in cases if c.get("result") == kind)
              for kind in ("PASS", "FAIL", "PARTIAL", "NOT_RUN")}
    counts["total"] = len(cases)
    recorded_clean = (isinstance(recorded, dict) and recorded.get("pass") is True
                      and not recorded.get("findings"))
    # Historical verdicts are never upgraded: readable/relocatable evidence is
    # not a business pass, and a clean native audit cannot rewrite old results.
    certified = bool(cases) and complete_matrix and all(c.get("result") == "PASS" for c in cases) \
        and recorded_clean and not findings
    exit_status = 0 if certified else 1
    record = {
        "schema_version": REPLAY_SCHEMA,
        "generated_by": {
            "tool": "tools/offline_contract_matrix",
            "entry": "run.py replay",
            "audit": "oracle.audit(report, *, evidence_root=...)",
        },
        "report": {
            "path": str(report_path),
            "sha256": sha256_bytes(raw),
            "schema_version": report.get("schema_version"),
            "sha256_after_replay": sha256_file(report_path),
        },
        "evidence_root": {
            "requested": str(root_arg),
            "resolved": str(root),
            "source": "explicit_override",
            "report_recorded": report.get("evidence_root"),
        },
        "original_case_results": counts,
        "original_case_rows": {c.get("id"): c.get("result") for c in cases},
        "original_recorded_oracle": copy.deepcopy(recorded),
        "native_replay": {"pass": not findings, "findings": [f.to_dict() for f in findings]},
        "scope": {
            "kind": "retained-evidence replay",
            "statement": (
                "RETAINED-EVIDENCE REPLAY only: the preserved request/response/fixture/"
                "ET-receipt bytes under the chosen evidence root are re-judged by the "
                "current native oracle. This is NOT a fresh real 41-case FF->ET->CWP "
                "chain run and NOT a new source acquisition."
            ),
            "proves": (
                "that the retained bytes still hash-match the report's claims and still "
                "satisfy the fixed CaseSpec contract and the current oracle"
            ),
            "does_not_prove": [
                "no production original was re-read and nothing was re-downloaded; no supplier call was made",
                "no fresh SourceVersionReader verification ran; source proofs are only replayed as recorded",
                "the 41-case chain was not re-executed; no fresh real chain evidence exists here",
                "no supplier or company figure is certified by this record",
                "historical FAIL/PARTIAL/NOT_RUN results, recorded findings and unknown/null usage are never upgraded",
            ],
            "fresh_41_chain_scope": (
                "a separate fresh run (node C evidence) is the only source of fresh "
                "chain results; this record never stands in for it"
            ),
        },
        "certified": certified,
        "exit_status": exit_status,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    # Only the exclusive temporary file is ours. Publishing a complete inode
    # with link is atomic and refuses an output created by another writer after
    # the early input checks; replace/rename would overwrite it on POSIX.
    staging = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                         dir=output.parent, prefix=".ff-replay-",
                                         suffix=".partial", delete=False) as stream:
            staging = Path(stream.name)
            json.dump(record, stream, ensure_ascii=False, indent=2)
        os.link(staging, output)
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)
    return exit_status


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw[:1] == ["replay"]:
        return _replay_main(raw[1:])
    parser = argparse.ArgumentParser(prog="w06-offline-contract-matrix")
    for name in ("cwp-project", "et-project", "owned-root", "out-root"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--workers", type=int, choices=range(1, WORKERS + 1), default=WORKERS,
                        help="concurrent worker groups (each owns an independent wiki/proxy)")
    parser.add_argument("--cases", action="append", default=None,
                        help="explicit supplemental case selection: comma-separated ids, "
                             "repeatable. Runs only the named subset; the report labels "
                             "itself supplemental, unselected known cases stay NOT_RUN and "
                             "the required-case authority never shrinks. Exit 0 speaks only "
                             "for the selected cases and is never a full-matrix pass.")
    args = parser.parse_args(raw)
    workers = args.workers
    start = time.monotonic()
    deadline = Deadline(BATCH_DEADLINE)
    ff_root, cwp_root, et_root = HERE.parent.parent, args.cwp_project.resolve(), args.et_project.resolve()
    guard = ProductionGuard(ff_root, cwp_root, et_root)
    protected = tuple(root / child for root in (ff_root, cwp_root, et_root) for child in ("config", "companies", "src", "scripts", "transcripts"))
    attempt = OwnedAttempt.create(args.owned_root, args.out_root, protected)
    results: list[CaseResult] = []
    binding: dict[str, Any] = {"verified": False}
    proofs: dict[str, Any] = {"proofs": {}}
    deps: list[Dependency] = []
    events: list[dict[str, Any]] = []
    registry = []
    base_registry, union, selection = [], [], None
    ctxs = []
    error = None
    stop_reason = None
    scheduling = None
    timer = PhaseTimer()
    cache_info = {"pyc_files": 0, "company_wiki_pyc": 0, "max_pyc_path_len": None}
    accounting: dict[str, Any] = {
        "launches": {
            "total_boot": 0,
            "total_exit": 0,
            "by_kind": {},
            "parent_calls": {},
            "parent_launch_total": 0,
        },
        "child_spans": {},
    }
    try:
        base_registry = _case_registry()
        union = case_registry.union_entries()
        if args.cases:
            ids = case_selection.parse_case_ids(args.cases)
            selection = case_selection.validate_selection(ids, [cid for cid, _ in union])
            registry = case_selection.select_entries(union, selection)
        else:
            selection = None
            registry = base_registry
        env = None
        for index in range(workers):
            ctxs.append(Context(ff_root=ff_root, cwp_root=cwp_root, et_root=et_root,
                                scratch=attempt.scratch / f"g{index + 1}",
                                out_root=attempt.output, deadline=deadline,
                                artifact_prefix=f"g{index + 1}.",
                                pycache_root=attempt.cache))
        env = ctxs[0].child_env()
        timer.count_launch("binding_probe")
        with timer.span("binding"):
            binding = _verify_binding(cwp_root / "src", et_root, env, deadline=deadline, cwd=ctxs[0].scratch)
        if not binding.get("verified"):
            raise RuntimeError("producer code binding is unverified")
        source_commits = _manifest_source_commits(ff_root)
        for repo, root, modules in (
            ("ff", ff_root, [
                "src/filing_fetch/jobs/fetch_filing.py", "src/filing_fetch/transcripts/transcript_tool_transport.py",
                "src/filing_fetch/transcripts/transcript_companion.py", "src/filing_fetch/transcripts/transcript_reuse_selection.py",
                "src/filing_fetch/domain/transcripts.py",
            ]),
            ("cwp", cwp_root, ["src/company_wiki/source_catalog/source_reader.py", "src/company_wiki/source_catalog/service.py", "src/company_wiki/source_catalog/config.py"]),
            ("et", et_root, ["transcript_tool.py", "transcript_api.py", "retrieval_runtime.py"]),
        ):
            timer.count_launch("git")
            deps.append(_dependency(repo, root, [_module_record(root, p) for p in modules], env=env,
                                    deadline=deadline, cwd=ctxs[0].scratch,
                                    source_commit=source_commits.get(repo)))
        # Independent worker groups: each seeds its own wiki and runs a disjoint
        # slice of the fixed case registry under the one shared deadline. The
        # slice is chosen by the static run-count estimate, not by position: position
        # round-robin put the three heaviest cases in one group (measured
        # 75.53s vs 59.80s) and made that group the critical path.
        entries = list(enumerate(registry))
        cost_model = _case_cost_estimates(registry)
        groups = case_scheduling.assign_groups(entries, workers=workers, cost=cost_model)
        scheduling = case_scheduling.balance_report(groups, cost_model, cost_source="static")
        done_by_pos: dict[int, CaseResult] = {}
        stops = []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(run_case_group, ctxs[index], groups[index], deadline)
                       for index in range(workers)]
            for future in futures:
                done, group_stop = future.result()
                done_by_pos.update(dict(done))
                if group_stop:
                    stops.append(group_stop)
            results = [done_by_pos[pos] for pos in sorted(done_by_pos)]
            stop_reason = "; ".join(dict.fromkeys(stops)) or None
            # The final proof starts only after all groups have stopped writing.
            # The same worker pool also proves each case-owned wiki under the
            # original batch deadline, with deterministic evidence merge keys.
            proof_contexts = list(_fixture_contexts(ctxs))
            timer.count_launch("fresh_source_proof", len(proof_contexts))
            with timer.span("fresh_source_proof"):
                pending_proofs = [(ctx.artifact_prefix.removesuffix("."), pool.submit(_fresh_proofs, ctx))
                                  for ctx in proof_contexts]
                proof_failure = None
                for scope_id, proof_future in pending_proofs:
                    try:
                        _merge_source_proofs(proofs, proof_future.result(), scope_id)
                    except Exception as exc:
                        _LOGGER.debug("fresh source proof failed for %s: %s", scope_id, type(exc).__name__, exc_info=True)
                        if proof_failure is None:
                            proof_failure = exc
                if proof_failure is not None:
                    # Retain any other group's completed observations in the
                    # partial report, but never certify a missing proof group.
                    raise proof_failure
    except Exception as exc:
        _LOGGER.debug("matrix batch failed: %s", type(exc).__name__, exc_info=True)
        error = redact_text(f"{type(exc).__name__}: {exc}")
    finally:
        try:
            fixture_contexts = list(_fixture_contexts(ctxs))
            for ctx in fixture_contexts:
                phases = getattr(ctx, "phases", None)
                if phases is not None:
                    timer.merge(phases)
            cache_info = cache_stats(attempt.cache)
            accounting = merge_launch_reports(
                [launch_report(ctx.scratch / "launches.jsonl") for ctx in fixture_contexts])
            parent_calls = timer.launch_counts()
            accounting["launches"]["parent_calls"] = parent_calls
            accounting["launches"]["parent_launch_total"] = sum(parent_calls.values())
            for phase, entry in accounting["child_spans"].items():
                if entry.get("status") == "measured":
                    timer.record(phase, entry["seconds"])
                else:
                    timer.mark_unknown(phase, entry.get("reason") or "nested child span unobserved")
            events = []
            for ctx in fixture_contexts:
                events.extend(guard_events(ctx.scratch))
            (attempt.output / "guard-events.json").write_text(json.dumps(events, indent=2), encoding="utf-8")
        finally:
            with timer.span("cleanup"):
                after = guard.snapshot()
                restore = attempt.cleanup()
                restore["production_metadata_unchanged"] = guard.unchanged(after)
                restore["restored"] &= restore["production_metadata_unchanged"]
    observed = {r.id for r in results}
    # Full runs report exactly the required base registry, exactly as before
    # this suite existed. Selection runs additionally carry honest NOT_RUN rows
    # for the supplemental ids so the selected/completed/skipped sets close.
    not_run_source = union if selection is not None else base_registry
    for cid, _ in not_run_source:
        if cid not in observed:
            spec = case_registry.resolve_spec(cid)
            reason = (case_selection.NOT_SELECTED_REASON
                      if selection is not None and cid not in set(selection["selected"])
                      else error or stop_reason or "batch deadline exhausted")
            results.append(CaseResult(id=cid, title=cid, declared_layer=spec.declared_layer, scope=spec.scope, expected=spec.expected(), result="NOT_RUN", diagnostics=[reason]))
    elapsed = time.monotonic() - start
    timer.record("total", elapsed)
    cost = {"real_provider_calls":0 if events and not any(e["op"] == "network_denied" for e in events) else None,
            "paid_usd":0 if events else None, "unknown_charge":None,
            "fixture_requests":sum(r.provider_counters.get("fixture_requests", 0) for r in results if isinstance(r.provider_counters.get("fixture_requests"), int)),
            "fixture_counter_scope":"observed local fixture GETs only; producer unknown usage stays null"}
    scope = {"batch_elapsed_seconds":round(elapsed, 4), "case_limit_seconds":CASE_TIMEOUT,
             "batch_deadline_seconds":BATCH_DEADLINE, "final_proof_reserve_seconds":PROOF_RESERVE_SECONDS,
             "workers":workers,
             "worker_isolation":"independent wiki/proxy per group and case-owned fixture; case chains stay together",
             "network_guard_boots":sum(e["op"] == "guard_boot" for e in events),
             "network_attempts_denied":sum(e["op"] == "network_denied" for e in events),
             "translation_attempts":sum(e["op"] == "translation_attempt" for e in events),
             "provider_boundary":"fixture response only; real supplier reachability/coverage is not proven",
             "phase_timing":timer.snapshot(), "launch_accounting":accounting,
             "bytecode_cache":cache_info,
             "case_scheduling":scheduling,
             "stop_reason":stop_reason,
             "error":error, "production_baseline_scope":"stat only; no real key/config bytes read or hashed"}
    if selection is not None:
        # Supplemental selection labelling: honest selected/completed/skipped
        # sets. This run can never be presented as the full required matrix.
        scope["selection"] = case_selection.summarize(
            selection, results=[r.to_dict() for r in results],
            known_ids=[cid for cid, _ in union])
    report = build_report(dependencies=deps, cases=results, cost=cost, scope=scope, restore=restore)
    report.update({"code_binding":binding, "required_cases":[c for c, _ in base_registry],
                   "supplemental_cases":[cid for cid, _ in union if case_registry.is_supplemental(cid)],
                   "evidence_root":str(attempt.output / "artifacts"), "source_proofs":proofs})
    findings = oracle_mod.audit(report)
    # Unmeasured downstream evidence cannot leave a base predicate labelled PASS.
    missing = {f.case_id for f in findings if f.vector in {"source_bytes_not_verified", "missing_bound_evidence", "invalid_bound_evidence"}}
    for case in report["cases"]:
        if case["id"] in missing and case["result"] == "PASS":
            case["result"] = "PARTIAL"
            case["diagnostics"].append("fresh byte/evidence verification did not close; base predicate alone is insufficient")
    by_id = {c["id"]:c["result"] for c in report["cases"]}
    for result in results:
        result.result = by_id[result.id]
    report["oracle"] = {"pass":not findings, "findings":[f.to_dict() for f in findings]}
    emit(report, attempt.output / "report.json")
    (attempt.output / "restore.json").write_text(json.dumps(restore, indent=2), encoding="utf-8")
    counts = {kind:sum(r.result == kind for r in results) for kind in ("PASS", "FAIL", "PARTIAL", "NOT_RUN")}
    if selection is not None:
        selected_set = set(selection["selected"])
        selected_rows = [r for r in results if r.id in selected_set]
        selected_ok = (bool(selected_rows) and all(r.result == "PASS" for r in selected_rows)
                       and not findings and not error)
        print(f"cases: {counts}; seconds={elapsed:.2f}; oracle findings={len(findings)}; "
              f"SUPPLEMENTAL selection={len(selection['selected'])} selected")
        print(f"report: {attempt.output / 'report.json'}")
        # Exit 0 certifies the selected cases only; the full required matrix
        # remains NOT_RUN in this report and needs its own complete run.
        return 0 if selected_ok else 1
    print(f"cases: {counts}; seconds={elapsed:.2f}; oracle findings={len(findings)}")
    print(f"report: {attempt.output / 'report.json'}")
    return 0 if results and all(r.result == "PASS" for r in results) and not findings and not error else 1


if __name__ == "__main__":
    import site

    site.addsitedir(str(Path(__file__).resolve().parents[1]))
    from cli_bootstrap import cli_bootstrap

    raise SystemExit(cli_bootstrap(main))
