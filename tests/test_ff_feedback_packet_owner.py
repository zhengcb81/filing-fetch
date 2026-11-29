"""Packet cold reads are independent of job and CLI composition."""

import json
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

from ff_runtime_feedback import FeedbackRouting, identity, publish


def test_real_native_packet_cold_read_without_loading_runtime(tmp_path):
    jobs = tmp_path / "jobs"
    base = identity("original-run", "original-attempt", "filing/invocation", "ff-cli/1/invocation", "v", labels={})
    row = {**base, "check_id": "execution-outcome", "expected": "completed", "actual": "owner_failure"}
    detail = {"schema_version": "ff-failure-detail/1", "reason": "owner_failure", "causes": []}
    assert publish([row], jobs_dir=jobs, detail=detail, routing=FeedbackRouting())
    root = jobs / "observations"
    ready, = root.glob("*.ready")
    before = {path.name: path.read_bytes() for path in root.iterdir() if path.is_file()}

    source = Path(__file__).resolve().parents[1] / "scripts"
    program = dedent("""
        from pathlib import Path
        import json
        import sys

        banned = {"ff_runtime_feedback", "ff_job_runner", "ff_job_store", "ff_configuration",
                  "ff_process_transport", "ff_scheduled_refresh", "sqlite3"}

        class NoOwnerRuntime:
            def find_spec(self, fullname, path=None, target=None):
                if fullname in banned:
                    raise ImportError(fullname)

        sys.path.insert(0, sys.argv[1])
        sys.meta_path.insert(0, NoOwnerRuntime())
        from ff_feedback_packets import read_native_diagnostic

        detail, unreadable = read_native_diagnostic(sys.argv[3], [Path(sys.argv[2])])
        assert unreadable is None and not banned.intersection(sys.modules)
        print(json.dumps(detail))
    """)
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", program, str(source), str(root), ready.stem],
        cwd=tmp_path, capture_output=True, check=False, text=True, timeout=45,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr
    actual = json.loads(result.stdout)
    assert actual == {**detail, **{field: base[field] for field in ("owner", "run_id", "attempt_id", "step_id")}}
    assert {path.name: path.read_bytes() for path in root.iterdir() if path.is_file()} == before
