"""The durable execution policy only needs its declared state and effect ports."""

from pathlib import Path
import shutil
import subprocess
import sys
from textwrap import dedent


def test_durable_job_preserves_original_outcome_when_delivery_fails(tmp_path):
    source = Path(__file__).resolve().parents[1] / "scripts"
    program = dedent("""
        from copy import deepcopy
        import sys

        denied = {
            "ff_job_store", "ff_job_engines", "ff_job_observation", "ff_process_transport",
            "ff_runtime_feedback", "ff_runtime_log", "ff_persistence", "ff_configuration",
            "ff_financial_statements", "ff_transcript_entrypoint", "sqlite3",
            "filing_fetch.composition", "filing_fetch.adapters",
        }
        class DenyHosts:
            def find_spec(self, fullname, path=None, target=None):
                if any(fullname == name or fullname.startswith(name + ".") for name in denied):
                    raise ImportError("job state/effects reached their concrete host: " + fullname)
        sys.path.insert(0, sys.argv[1])
        sys.meta_path.insert(0, DenyHosts())

        from filing_fetch.usecases.job_actions import reconcile
        from filing_fetch.usecases.job_execution import run_job
        from filing_fetch.usecases.job_state import RunCoordinates

        class Lock:
            def __init__(self, state):
                self.state = state

            def release(self):
                self.state.locked = False

        class State:
            def __init__(self):
                self.locked = False
                self.saved = {
                    "owner_job_id": "original-job", "kind": "statements.acquire",
                    "request": {"intent": "refresh"}, "request_hash": "original-digest",
                    "status": "queued", "attempts": 0,
                }
                self.writes = []

            def acquire_lock(self, job_id, timeout_seconds):
                assert job_id == self.saved["owner_job_id"] and not self.locked
                self.locked = True
                return Lock(self)

            def load(self, job_id):
                assert job_id == self.saved["owner_job_id"]
                return deepcopy(self.saved)

            def load_checked(self, job_id, *, fix):
                assert fix is True
                return self.load(job_id), False

            def write_locked(self, record):
                assert self.locked
                self.saved = deepcopy(record)
                self.writes.append(record["status"])
                return deepcopy(self.saved)

        class Engine:
            calls = 0

            def execute(self, kind, request, *, timeout_seconds, stats):
                assert state.locked and state.saved["status"] == "running"
                assert kind == "statements.acquire" and request["intent"] == "refresh"
                assert state.saved["attempts"] == 1 and timeout_seconds == 10
                self.calls += 1
                stats["calls"] += 1
                return {
                    "status": "complete", "statements": [],
                    "usage": {"http_requests": 1, "response_bytes": 6, "cost_usd": "0.35"},
                }, stats

        class Observations:
            def transition(self, record, entry):
                assert state.saved["status"] == record["status"]

            def publish(self, record, *, started):
                assert state.saved["status"] == record["status"]
                if not started:
                    raise OSError("delivery failed after terminal state was stored")

            def statement_detail(self, envelope):
                return None

        state, engine = State(), Engine()
        coordinates = RunCoordinates(owner_pid=101, code_version="fixed-source",
                                     run_id="caller", attempt_id="original-attempt")
        def invoke():
            return run_job(state, "original-job", coordinates=coordinates, engine=engine,
                           diagnostics=Observations(), timeout_seconds=10)

        try:
            invoke()
        except OSError as error:
            assert str(error) == "delivery failed after terminal state was stored"
        else:
            raise AssertionError("fixture did not interrupt delivery")
        final, executed = invoke()
        assert executed is False and engine.calls == 1 and not state.locked
        assert state.writes == ["running", "succeeded"]
        assert final["owner_job_id"] == "original-job" and final["execution_count"] == 1
        assert final["feedback_identity"] == {"run_id": "caller", "attempt_id": "original-attempt"}
        assert final["cost_state"] == "known" and final["cost"]["value"] == "0.35"
        class ReadOnlySources:
            reads = 0

            def lookup_statements(self, request, *, stats):
                assert state.locked and request == {"intent": "reuse_only"}
                self.reads += 1
                return {"status": "complete", "statements": []}

        state.saved.update(status="unknown", status_known=False)
        sources = ReadOnlySources()
        restored, replayed = reconcile(state, "original-job", idempotency_key="one-read",
                                      sources=sources, diagnostics=Observations(), expected_attempt=1)
        assert not replayed and restored["derived_by"] == "reconcile_read_only"
        assert restored["cost"] == final["cost"] and restored["spend_evidence"] == final["spend_evidence"]
        assert restored["execution_count"] == 1 and engine.calls == sources.reads == 1
        again, replayed = reconcile(state, "original-job", idempotency_key="one-read",
                                    sources=sources, diagnostics=Observations(), expected_attempt=1)
        assert replayed and again == restored and sources.reads == 1
        assert not denied.intersection(sys.modules)
    """)
    completed = subprocess.run(
        [sys.executable, "-I", "-B", "-c", program, str(source)], cwd=tmp_path,
        capture_output=True, text=True, check=False, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert completed.returncode == 0, completed.stderr


def test_durable_runner_fingerprint_binds_all_statement_effect_and_receipt_sources(tmp_path):
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    installed = tmp_path / "install"
    shutil.copytree(scripts, installed, ignore=shutil.ignore_patterns("__pycache__"))
    program = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "import ff_job_runner; print(ff_job_runner._RUNNER_VERSION)"
    )

    def fingerprint():
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c", program, str(installed)],
            cwd=tmp_path, capture_output=True, text=True, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    original = fingerprint()
    assert len(original) == 64
    for name in ("ff_financial_statements.py", "ff_statement_usecase.py", "ff_statement_feedback.py",
                 "ff_feedback_cli.py", "ff_feedback_delivery.py", "ff_feedback_diagnostic.py", "ff_feedback_context.py"):
        source = installed / name
        before = source.read_bytes()
        source.write_bytes(before + b"\n# Different installed statement owner source\n")
        try:
            assert fingerprint() != original, name
        finally:
            source.write_bytes(before)
