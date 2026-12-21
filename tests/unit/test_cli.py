from typer.testing import CliRunner

from tryout.cli import app

SUBCOMMANDS = (
    "mine",
    "build",
    "validate",
    "freeze",
    "run",
    "grade",
    "report",
    "status",
    "doctor",
    "secrets",
    "spike",
)

runner = CliRunner()


def test_help_lists_commands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0, result.output
    for name in SUBCOMMANDS:
        assert name in result.output, name


def test_unimplemented_command_exits_2() -> None:
    result = runner.invoke(app, ["report"])
    assert result.exit_code == 2
    assert "not implemented yet" in result.output
