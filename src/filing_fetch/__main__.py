"""``python -m filing_fetch`` runs the published short-filing CLI."""

from filing_fetch.transport.ff_runtime_feedback import cli_exit

from filing_fetch.cli.short_filing import main

if __name__ == "__main__":
    raise SystemExit(cli_exit(main))
