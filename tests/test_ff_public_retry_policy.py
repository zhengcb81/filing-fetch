"""Public retry policy stays pure and uses only the current deadline remainder."""

from pathlib import Path
import subprocess
import sys

import pytest

from support import no_provider_observation


def test_public_retry_constants_and_deadline_have_no_host_imports(tmp_path):
    src = Path(__file__).resolve().parents[1] / "src"
    program = """
import sys
blocked = ("filing_fetch.adapters", "filing_fetch.composition", "filing_fetch.cli",
           "filing_fetch.host", "filing_fetch.transport.ff_process_transport",
           "filing_fetch.transport.ff_runtime_feedback",
           "filing_fetch.transport.ff_owner_paths", "filing_fetch.transport.ff_configuration")
class BlockHost:
    def find_spec(self, fullname, path=None, target=None):
        if any(fullname == name or fullname.startswith(name + ".") for name in blocked):
            raise ImportError("pure root export loaded " + fullname)
sys.path.insert(0, sys.argv[1])
sys.meta_path.insert(0, BlockHost())

import filing_fetch as api
from filing_fetch import (CATALOG_LOCKED_BACKOFF_JITTER, CATALOG_LOCKED_BACKOFF_MAX_SECONDS,
                          CATALOG_LOCKED_BACKOFF_MULTIPLIER, CATALOG_LOCKED_BACKOFF_SECONDS,
                          filing_operation_deadline)
assert (CATALOG_LOCKED_BACKOFF_SECONDS, CATALOG_LOCKED_BACKOFF_MAX_SECONDS,
        CATALOG_LOCKED_BACKOFF_MULTIPLIER, CATALOG_LOCKED_BACKOFF_JITTER) == (5.0, 60.0, 2.0, 0.2)
assert "filing_operation_deadline" in api.__all__
assert callable(filing_operation_deadline)
assert not set(blocked).intersection(sys.modules)
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", program, str(src)], cwd=tmp_path,
        capture_output=True, text=True, check=False, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(("end", "expected"), [(105.75, [0.25]), (106.0, [])])
def test_catalog_retry_wait_uses_time_after_the_producer_refusal(monkeypatch, tmp_path, end, expected):
    import json

    from filing_fetch.transport.ff_errors import FilingFetchError
    from filing_fetch.adapters import transport
    from filing_fetch import clock as _clock

    now = 100.0
    sleeps = []
    invocations = []

    def refused(*args, timeout_seconds, **ignored):
        nonlocal now
        invocations.append(timeout_seconds)
        now = end
        return b"", json.dumps({
            "status": "failed",
            "error_type": "catalog_busy",
            "acquisition_observation": no_provider_observation(),
        }).encode("utf-8"), 1

    def wait(seconds):
        nonlocal now
        sleeps.append(seconds)
        now += seconds

    monkeypatch.setattr(_clock.time, "monotonic", lambda: now)
    monkeypatch.setattr(_clock.time, "sleep", wait)
    monkeypatch.setattr(transport.random, "uniform", lambda low, high: 0.0)
    monkeypatch.setattr(transport, "_run_bounded_json", refused)
    with pytest.raises(FilingFetchError) as caught:
        transport.run_catalog_request(command=["offline-owner"], root=tmp_path, action="ensure", deadline=106.0)

    assert sleeps == expected
    assert invocations == [6.0] and now == 106.0
    assert caught.value.code == "upstream_error" and caught.value.attempts == 1
    assert caught.value.upstream_cause["code"] == "catalog_busy"
