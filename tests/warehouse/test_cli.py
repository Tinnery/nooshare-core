from typer.testing import CliRunner

from nooshare_core.warehouse.cli import app

runner = CliRunner()


def test_cli_run_default_param():
    """Validate run command with default argument.

    The app has more than one command (run, serve), so the command must be
    invoked explicitly; a bare invocation exits with code 2 (missing command).
    """
    result = runner.invoke(app, ["run"])
    assert result.exit_code == 0
    assert "Hello system" in result.output


def test_cli_run_explicit_name():
    """Validate run command with an explicit --name."""
    result = runner.invoke(app, ["run", "--name", "matrix"])
    assert result.exit_code == 0
    assert "Hello matrix" in result.output
