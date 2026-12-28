"""Regression checks for CLI module importability and safe persistence defaults."""

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
CLI_PATH = ROOT / "nooshare_core" / "strategy" / "cli.py"


def test_cli_module_is_valid_python():
    source = CLI_PATH.read_text(encoding="utf-8")
    compile(source, str(CLI_PATH), "exec")


def test_backtest_cli_does_not_persist_by_default():
    tree = ast.parse(CLI_PATH.read_text(encoding="utf-8"))
    run_command = next(
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "run"
    )
    persist_index = next(
        index for index, arg in enumerate(run_command.args.args)
        if arg.arg == "persist"
    )
    default_index = persist_index - (
        len(run_command.args.args) - len(run_command.args.defaults)
    )
    default = run_command.args.defaults[default_index]
    assert isinstance(default, ast.Call)
    assert default.args
    assert isinstance(default.args[0], ast.Constant)
    assert default.args[0].value is False


def test_create_experiment_uses_a_valid_strftime_format():
    tree = ast.parse(CLI_PATH.read_text(encoding="utf-8"))
    create_experiment = next(
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "create_experiment"
    )
    calls = [
        node for node in ast.walk(create_experiment)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "strftime"
    ]
    assert len(calls) == 1
    assert calls[0].args
    assert isinstance(calls[0].args[0], ast.Constant)
    assert isinstance(calls[0].args[0].value, str)


def test_legacy_run_experiment_cannot_write_incomplete_canonical_runs():
    """The retired signal-only command must not write experiment_run or signals."""
    tree = ast.parse(CLI_PATH.read_text(encoding="utf-8"))
    command = next(
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "run_experiment"
    )
    source_constants = [
        node.value for node in ast.walk(command)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]
    assert any("已停用" in value for value in source_constants)
    assert any("strategy run --persist" in value for value in source_constants)
    forbidden_calls = {
        "execute_sql", "save_signals", "get_connection", "commit",
    }
    calls = [
        node for node in ast.walk(command)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in forbidden_calls
    ]
    assert not calls
    assert any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "typer"
        and node.func.attr == "Exit"
        for node in ast.walk(command)
    )


def test_legacy_run_is_retired_and_points_at_the_provider_path():
    """`strategy run` must refuse instead of driving the legacy RunPackage path."""
    tree = ast.parse(CLI_PATH.read_text(encoding="utf-8"))
    command = next(
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "run"
    )
    source_constants = [
        node.value for node in ast.walk(command)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]
    assert any("已停用" in value for value in source_constants)
    # a retirement that does not say what to use instead is just a dead end
    assert any("strategy signal generate" in value for value in source_constants)
    assert any("backtest portfolio-run" in value for value in source_constants)

    called = {
        node.func.id
        for node in ast.walk(command)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    imported = {
        alias.name
        for node in ast.walk(command)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
    }
    assert "run_backtest_v2" not in called | imported
    assert not ({"execute_sql", "persist_run_package", "get_connection"} & called)
    assert any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "typer"
        and node.func.attr == "Exit"
        for node in ast.walk(command)
    )


def test_legacy_run_exits_nonzero_without_producing_a_run():
    """Behavioural check: the retired command refuses and writes nothing."""
    from typer.testing import CliRunner

    from nooshare_core.strategy.cli import app

    result = CliRunner().invoke(app, ["run"])
    assert result.exit_code == 2
    assert "已停用" in result.output
    assert "strategy signal generate" in result.output
    assert "--universe-dataset" in result.output
    assert "--universe-file" in result.output

    # the legacy options still parse, so an old invocation gets the retirement
    # notice rather than a confusing "no such option"
    with_options = CliRunner().invoke(
        app, ["run", "--indicator", "volume_zscore_20", "--persist"]
    )
    assert with_options.exit_code == 2
    assert "已停用" in with_options.output
