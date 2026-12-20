"""Public CLI composition package (published short-filing entry)."""

from filing_fetch.transport.ff_runtime_feedback import cli_exit

from filing_fetch.cli.short_filing import main  # noqa: F401


def console_main() -> int:
    """Console-script entry of the installed wheel: the published short-filing CLI."""
    return cli_exit(main)
