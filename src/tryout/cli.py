"""The `tryout` command line."""

from __future__ import annotations

import typer

app = typer.Typer(
    name="tryout",
    help="Mine a repo's merged pull requests into sealed tasks and measure coding agents on them.",
    no_args_is_help=True,
    add_completion=False,
)

_PASSTHROUGH = {"allow_extra_args": True, "ignore_unknown_options": True}


def _not_implemented(name: str) -> None:
    typer.echo(f"tryout {name}: not implemented yet", err=True)
    raise typer.Exit(2)


def _stub(name: str, summary: str) -> None:
    def command(ctx: typer.Context) -> None:
        _not_implemented(name)

    command.__doc__ = summary
    app.command(name, context_settings=_PASSTHROUGH)(command)


for _name, _summary in (
    ("mine", "Collect merged pull requests and turn them into candidate tasks."),
    ("build", "Build a repo's base and dependency images from its recipe."),
    ("validate", "Check that hidden tests fail before the fix and pass after it."),
    ("freeze", "Freeze a repo's validated tasks and record their hashes."),
    ("run", "Run a campaign's queued jobs in sandboxed containers."),
    ("grade", "Grade finished runs against the hidden tests."),
    ("report", "Build the Markdown and SVG results report."),
    ("status", "Show lanes, progress and ETA for a campaign."),
    ("doctor", "Check the machine and setup before a campaign night."),
    ("secrets", "Store, check and scan subscription credentials."),
    ("spike", "Run one agent once in the sandbox to record its behaviour."),
):
    _stub(_name, _summary)
