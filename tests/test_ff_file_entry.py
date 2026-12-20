"""Legacy file launch and public Python compatibility from a cold process."""

from pathlib import Path
import subprocess
import sys


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SRC = Path(__file__).resolve().parents[1] / "src"


def _run(args, cwd):
    return subprocess.run(
        [sys.executable, "-B", *args], cwd=cwd, capture_output=True, check=False, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def test_old_file_launch_and_owner_import_are_independent(tmp_path):
    cli = _run(["-E", str(SCRIPTS / "fetch_filing.py"), "--help"], tmp_path)
    assert cli.returncode == 0 and b"usage: filing-fetch" in cli.stdout, cli.stderr

    check = """
import sys
sys.path.insert(0, sys.argv[1])
import filing_fetch.jobs.fetch_filing as entry
from filing_fetch.composition import complete_filing_v2, identify_company, resolve_filing
from filing_fetch.cli.short_filing import main
assert {k for k in vars(entry) if k.startswith('_') and not k.startswith('__')} == set()
assert set(entry.__all__) <= set(vars(entry))
assert entry.complete_filing_v2 is complete_filing_v2
assert entry.identify_company is identify_company
assert entry.resolve_filing is resolve_filing
assert entry.main is main
"""
    cold = _run(["-I", "-c", check, str(SRC)], tmp_path)
    assert cold.returncode == 0, cold.stderr
