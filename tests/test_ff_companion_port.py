"""The filing envelope only knows a replaceable companion port."""

from pathlib import Path
import subprocess
import sys
from textwrap import dedent


def test_complete_filing_with_only_the_companion_protocol(tmp_path):
    src = Path(__file__).resolve().parents[1] / "src"
    program = dedent("""
        import sys
        class DenyOwners:
            def find_spec(self, fullname, path=None, target=None):
                if any(fullname == prefix or fullname.startswith(prefix + ".") for prefix in denied):
                    raise ImportError("unexpected host dependency: " + fullname)

        denied = (
            "filing_fetch.adapters", "filing_fetch.composition", "filing_fetch.cli",
            "filing_fetch.transport.ff_company_wiki_connection",
            "filing_fetch.transport.ff_configuration", "filing_fetch.jobs.ff_job_store",
            "filing_fetch.transcripts.transcript_tool_transport", "sqlite3", "requests",
            "urllib.request", "httpx",
        )
        sys.path.insert(0, sys.argv[1])
        sys.meta_path.insert(0, DenyOwners())
        from filing_fetch.usecases.complete import complete_with_transcript

        raw = dict(schema_version="2.0", document_id="urn:test:document:one",
                   source_id="urn:test:source:one", content_sha256="a" * 64,
                   byte_size=42, mime_type="application/pdf")
        transcript = dict(raw, document_id="urn:test:document:two", source_id="urn:test:source:two",
                          content_sha256="b" * 64, mime_type="text/plain")
        handle = dict(source_ref=raw, document_kind="annual_report", fiscal_year=2025,
                      fiscal_period=None, resolution_outcome="reused_existing", download_events=0,
                      company_identity=dict(canonical_name="Fixture Issuer", market="US",
                                            security_id="TEST", exchange="NASDAQ", verified=True, active=True))
        request = dict(company_query="TEST", schema_version="2.0", document_kind="annual_report",
                       market="US", fiscal_year=2025, as_of_date="2026-08-10", mode="exact",
                       filing_intent="reuse_only", companion_transcript=dict(intent="reuse_only",
                                                                            fiscal_year=2025, fiscal_quarter=4))

        class ExistingTranscript:
            company_wiki_calls = 0

            def lookup_exact(self, **scope):
                assert scope["identity"]["security_id"] == "TEST"
                assert scope["fiscal_year"] == 2025 and scope["fiscal_quarter"] == 4
                self.company_wiki_calls = 2
                return dict(status="found", source_ref=transcript, provider_calls=0)

            def acquire_exact(self, **scope):
                raise AssertionError("existing material must not start ET")

        stats = dict(calls=3, downloads=0)
        result = complete_with_transcript(request=request, handle=handle, stats=stats,
                                          open_transcript=ExistingTranscript)
        assert result["filing"]["source_ref"] == raw
        assert result["transcript"]["source_ref"] == transcript
        assert result["transcript"]["status"] == "reused"
        assert result["calls"] == 5 and result["downloads"] == 0

        def absent_owner():
            raise FileNotFoundError("configured transcript owner unavailable")

        result = complete_with_transcript(request=request, handle=handle, stats=stats,
                                          open_transcript=absent_owner)
        assert result["filing"]["source_ref"] == raw
        assert result["transcript"]["reason"] == "transcript_transport_unavailable:FileNotFoundError"
        assert result["calls"] == 5 and result["downloads"] == 0

        no_companion = {key: value for key, value in request.items() if key != "companion_transcript"}
        result = complete_with_transcript(request=no_companion, handle=handle, stats=stats,
                                          open_transcript=absent_owner)
        assert result["transcript"]["status"] == "not_requested"
        assert not set(denied).intersection(sys.modules)
    """)
    completed = subprocess.run(
        [sys.executable, "-I", "-B", "-c", program, str(src)],
        cwd=tmp_path, capture_output=True, check=False, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert completed.returncode == 0, completed.stderr
