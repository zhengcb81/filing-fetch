"""The job recovery policy runs using only read capabilities."""

from pathlib import Path
import subprocess
import sys
from textwrap import dedent


def test_cold_recovery_policy_only_needs_the_read_port(tmp_path):
    source = Path(__file__).resolve().parents[1] / "src"
    program = dedent("""
        import sys

        blocked = {
            "filing_fetch.jobs.ff_job_runner", "filing_fetch.jobs.ff_job_engines",
            "filing_fetch.jobs.ff_job_store", "filing_fetch.transport.ff_process_transport",
            "filing_fetch.transport.ff_configuration",
            "filing_fetch.statements.ff_financial_statements",
            "filing_fetch.transcripts.ff_transcript_entrypoint", "sqlite3",
            "filing_fetch.composition", "filing_fetch.adapters",
        }

        class RuntimeBlock:
            def find_spec(self, fullname, path=None, target=None):
                if fullname in blocked:
                    raise ImportError(fullname)

        sys.path.insert(0, sys.argv[1])
        sys.meta_path.insert(0, RuntimeBlock())

        from filing_fetch.jobs.ff_job_recovery import query_recovery

        class ExistingSources:
            def __init__(self):
                self.seen = []

            def lookup_filing(self, request, *, stats):
                self.seen.append(("filing", request))
                return {"status": "gap", "filing": {"status": "gap", "reason": "local_catalog_not_found"}}

            def lookup_statements(self, request, *, stats):
                self.seen.append(("statements", request))
                return {"status": "unavailable"}

            def lookup_transcript(self, request, *, stats):
                self.seen.append(("transcript", request))
                return {"status": "not_found", "reason": "original_transcript_absent"}

        sources = ExistingSources()
        attempts = {
            "filing.acquire": {"filing_intent": "fetch_if_missing", "mode": "latest_as_of"},
            "statements.acquire": {"intent": "refresh", "continuation": "old", "acquisition_limits": {}},
            "transcript.acquire": {"intent": "fetch_if_missing", "acquisition_limits": {}},
        }
        for kind, request in attempts.items():
            status, error, result = query_recovery(
                kind, request, owner_job_id="original-job", sources=sources,
            )
            assert status == "failed" and result["downloads"] == 0
            assert error["correlation_id"] == "original-job"
        assert sources.seen == [
            ("filing", attempts["filing.acquire"]),
            ("statements", {"intent": "reuse_only"}),
            ("transcript", {"intent": "reuse_only"}),
        ]
        assert not blocked.intersection(sys.modules)
    """)
    run = subprocess.run(
        [sys.executable, "-I", "-B", "-c", program, str(source)], cwd=tmp_path,
        capture_output=True, text=True, check=False, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert run.returncode == 0, run.stderr
