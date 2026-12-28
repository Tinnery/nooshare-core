"""Architecture guardrails for the unified nooshare-core monolith.

These tests are intentionally AST/filesystem based: they fail on the shape of
the code, not on runtime behaviour, so a dependency inversion or a second
database/hash/migration authority is caught before tests or reviewers depend on
it.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PKG_ROOT = REPO_ROOT / "nooshare_core"
STRATEGY_ROOT = PKG_ROOT / "strategy"
BACKTEST_ROOT = PKG_ROOT / "backtest"
WAREHOUSE_ROOT = PKG_ROOT / "warehouse"

DB_DRIVERS = frozenset(
    {"psycopg", "psycopg2", "sqlalchemy", "asyncpg", "sqlite3", "alembic"}
)
SQL_LITERAL_RE = re.compile(
    r"(?:SELECT\s+[\s\S]+?\s+FROM\s|INSERT\s+INTO\s|UPDATE\s+\w+\s+SET\s|"
    r"DELETE\s+FROM\s|CREATE\s+TABLE\s|ALTER\s+TABLE\s|DROP\s+TABLE\s)",
    re.IGNORECASE,
)


def _python_files(root: Path) -> list[Path]:
    return sorted(
        path
        for path in root.rglob("*.py")
        if "__pycache__" not in path.parts
    )


def _module_name(path: Path) -> str:
    rel = path.relative_to(REPO_ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _import_targets(path: Path) -> set[str]:
    """Return absolute-ish module targets referenced by one source file."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    module = _module_name(path)
    package_parts = module.split(".") if path.name == "__init__.py" else module.split(".")[:-1]
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                targets.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                keep = len(package_parts) - (node.level - 1)
                base = ".".join(package_parts[: max(keep, 0)])
                target = f"{base}.{node.module}" if node.module else base
            else:
                target = node.module or ""
            if target:
                targets.add(target)
                for alias in node.names:
                    if alias.name != "*":
                        targets.add(f"{target}.{alias.name}")
    return targets


def _docstring_node_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(
                body[0].value, ast.Constant
            ) and isinstance(body[0].value.value, str):
                ids.add(id(body[0].value))
    return ids


def test_strategy_backtest_warehouse_dependency_direction() -> None:
    """Allowed: strategy -> backtest -> warehouse and strategy -> warehouse."""
    violations: list[tuple[str, str]] = []
    for path in _python_files(PKG_ROOT):
        module = _module_name(path)
        targets = _import_targets(path)
        if module == "nooshare_core.warehouse" or module.startswith("nooshare_core.warehouse."):
            for target in targets:
                if target.startswith(("nooshare_core.backtest", "nooshare_core.strategy")):
                    violations.append((module, target))
        elif module == "nooshare_core.backtest" or module.startswith("nooshare_core.backtest."):
            for target in targets:
                if target.startswith("nooshare_core.strategy"):
                    violations.append((module, target))
    assert violations == [], "dependency direction violations: " + ", ".join(
        f"{source} -> {target}" for source, target in violations
    )


def test_strategy_and_backtest_have_zero_database_access_code() -> None:
    """No driver imports, SQL strings, connections or cursor calls outside Warehouse."""
    violations: list[str] = []
    for root in (STRATEGY_ROOT, BACKTEST_ROOT):
        for path in _python_files(root):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            rel = path.relative_to(REPO_ROOT).as_posix()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        if top in DB_DRIVERS:
                            violations.append(f"{rel}: imports database driver {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    module = node.module or ""
                    top = module.split(".", 1)[0]
                    if top in DB_DRIVERS:
                        violations.append(f"{rel}: imports database driver {module}")
                    if module.startswith(
                        (
                            "nooshare_core.warehouse.database",
                            "nooshare_core.warehouse.schema",
                            "nooshare_core.warehouse.migrations",
                            "nooshare_core.warehouse.migration",
                            "nooshare_core.warehouse.executor",
                        )
                    ):
                        violations.append(f"{rel}: imports Warehouse internals {module}")
                elif isinstance(node, ast.Call):
                    func = node.func
                    name = (
                        func.attr
                        if isinstance(func, ast.Attribute)
                        else func.id
                        if isinstance(func, ast.Name)
                        else ""
                    )
                    if name in {"execute", "executemany", "executescript", "cursor"}:
                        violations.append(f"{rel}: database call {name}()")
            docstrings = _docstring_node_ids(tree)
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and id(node) not in docstrings
                    and SQL_LITERAL_RE.search(node.value)
                ):
                    violations.append(f"{rel}: inline SQL string literal")
    assert violations == [], "\n".join(violations)


def test_warehouse_is_the_only_database_implementation() -> None:
    """ORM, migrations, engine, drivers and repositories live only in Warehouse."""
    violations: list[str] = []
    for path in _python_files(PKG_ROOT):
        if path.is_relative_to(WAREHOUSE_ROOT):
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".", 1)[0] in DB_DRIVERS:
                        violations.append(f"{rel}: driver import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if (node.module or "").split(".", 1)[0] in DB_DRIVERS:
                    violations.append(f"{rel}: driver import {node.module}")
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id in {
                    "create_engine",
                    "mapped_column",
                    "declarative_base",
                }:
                    violations.append(f"{rel}: database construction call {node.func.id}")
    # No duplicate SQLAlchemy schema package or migration tree outside Warehouse.
    for path in _python_files(PKG_ROOT):
        if path.is_relative_to(WAREHOUSE_ROOT):
            continue
        text = path.read_text(encoding="utf-8")
        if "declarative_base(" in text or "mapped_column(" in text:
            violations.append(f"{path.relative_to(REPO_ROOT)}: ORM model outside Warehouse")
    assert not (PKG_ROOT / "migrations").exists()
    assert not (PKG_ROOT / "schema").exists()
    assert not (PKG_ROOT / "database").exists()
    assert violations == [], "\n".join(violations)


def test_migration_histories_and_ledgers_stay_separate() -> None:
    """Two preserved histories with distinct version tables and root configs."""
    migrations = WAREHOUSE_ROOT / "migrations"
    assert (migrations / "warehouse_history" / "versions").is_dir()
    assert (migrations / "finance_history" / "versions").is_dir()
    assert not (migrations / "versions").exists()
    assert (REPO_ROOT / "alembic.ini").exists()
    assert (REPO_ROOT / "alembic-finance.ini").exists()

    warehouse_ini = (REPO_ROOT / "alembic.ini").read_text(encoding="utf-8")
    finance_ini = (REPO_ROOT / "alembic-finance.ini").read_text(encoding="utf-8")
    assert "warehouse_history" in warehouse_ini
    assert "finance_history" in finance_ini
    import configparser

    for ini_path in (REPO_ROOT / "alembic.ini", REPO_ROOT / "alembic-finance.ini"):
        cfg = configparser.ConfigParser()
        cfg.read(ini_path)
        assert not cfg.has_option("alembic", "sqlalchemy.url")

    warehouse_env = (migrations / "warehouse_history" / "env.py").read_text(encoding="utf-8")
    finance_env = (migrations / "finance_history" / "env.py").read_text(encoding="utf-8")
    assert "warehouse_alembic_version" in warehouse_env
    assert "nooshare_core_alembic_version" in finance_env
    # Finance history is scoped to finance.* only, and records ownership so
    # adopted tables survive downgrade.
    assert 'FINANCE_SCHEMA' in finance_env
    finance_rev = (
        migrations / "finance_history" / "versions" / "20261228_0001_finance_schema.py"
    ).read_text(encoding="utf-8")
    assert "created_by_migration" in finance_rev
    assert "DROP TABLE" in finance_rev
    assert "_validate_existing_table" in finance_rev


def test_signal_dataset_hash_has_one_canonical_authority() -> None:
    """All dataset identity hashing comes from Backtest's signal_dataset module."""
    definitions: dict[str, list[str]] = {
        "dataset_content_hash": [],
        "canonical_signal": [],
        "sort_signals": [],
    }
    for path in _python_files(PKG_ROOT):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in definitions:
                definitions[node.name].append(path.relative_to(REPO_ROOT).as_posix())
    canonical = "nooshare_core/backtest/historical_runtime/signal_dataset.py"
    for name, owners in definitions.items():
        assert owners == [canonical], f"{name} has multiple authorities: {owners}"
    validation = (STRATEGY_ROOT / "signals" / "validation.py").read_text(encoding="utf-8")
    assert "from nooshare_core.backtest.historical_runtime.signal_dataset import" in validation
    assert "dataset_content_hash" in validation
    assert "sort_signals" in validation


def test_no_public_tunnel_module_cli_or_api_remains() -> None:
    assert not (PKG_ROOT / "tunnel").exists()
    for path in _python_files(PKG_ROOT):
        text = path.read_text(encoding="utf-8")
        assert "nooshare_core.tunnel" not in text
        assert "nooshare_core.tunnel" not in _import_targets(path)
    cli_source = (PKG_ROOT / "cli.py").read_text(encoding="utf-8")
    assert '"tunnel"' not in cli_source
    assert "_tunnel" not in cli_source

    script = REPO_ROOT / "scripts" / "ci" / "pro_tunnel.py"
    assert script.is_file()
    script_source = script.read_text(encoding="utf-8")
    assert "from nooshare_core" not in script_source
    assert "import nooshare_core" not in script_source
    assert "nooshare_core.tunnel" not in script_source
    compile(script_source, str(script), "exec")


def test_legacy_reference_implementations_are_restored() -> None:
    """Frozen reference paths remain present for differential tests, not deleted."""
    for rel in (
        "nooshare_core/backtest/historical_runtime/executor.py",
        "nooshare_core/backtest/historical_runtime/ledger.py",
        "nooshare_core/backtest/historical_runtime/portfolio_runner.py",
        "nooshare_core/strategy/trade_decision/decision.py",
        "nooshare_core/strategy/contract/runpackage.py",
        "nooshare_core/strategy/tasks/run_backtest_v2.py",
        "nooshare_core/strategy/theses/first_volume/legacy.py",
    ):
        assert (REPO_ROOT / rel).is_file(), f"legacy reference path missing: {rel}"
    assert (REPO_ROOT / "tests/strategy/test_runpackage.py").is_file()
    assert (REPO_ROOT / "tests/strategy/test_decision.py").is_file()
    assert (REPO_ROOT / "tests/strategy/unit/test_valuation_conventions.py").is_file()
    assert (REPO_ROOT / "tests/strategy/unit/test_resumption_pre_close.py").is_file()
    assert (REPO_ROOT / "tests/backtest/historical_runtime/test_executor_ledger.py").is_file()


def test_strategy_artifact_builder_is_an_independent_plugin_wheel() -> None:
    """Thesis artifacts are own plugin wheels, never the whole nooshare_core wheel."""
    source = (STRATEGY_ROOT / "contract" / "artifact.py").read_text(encoding="utf-8")
    facade = (STRATEGY_ROOT / "artifacts" / "build.py").read_text(encoding="utf-8")
    assert '["uv", "build"' not in source
    assert "nooshare_plugin_" in source
    assert "entry_points.txt" in source
    assert "plugin_identity.json" in source
    assert "RECORD" in source
    assert "build_plugin_artifact" in facade


def test_import_linter_contracts_are_configured() -> None:
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "[tool.importlinter]" in pyproject
    assert "nooshare_core.strategy" in pyproject
    assert "nooshare_core.backtest" in pyproject
    assert "nooshare_core.warehouse" in pyproject
    assert "forbidden" in pyproject


@pytest.mark.parametrize(
    "forbidden_path",
    [
        "nooshare_core/database",
        "nooshare_core/schema",
        "nooshare_core/migrations",
        "nooshare_core/tunnel",
    ],
)
def test_legacy_public_paths_are_removed(forbidden_path: str) -> None:
    assert not (REPO_ROOT / forbidden_path).exists()


def test_tests_never_default_to_a_shared_database() -> None:
    """Integration tests must require an explicit disposable DATABASE_URL."""
    offenders: list[str] = []
    pattern = re.compile(r'os\.environ\.get\(\s*"DATABASE_URL"\s*,\s*["\']postgresql')
    for path in _python_files(REPO_ROOT / "tests"):
        text = path.read_text(encoding="utf-8")
        if pattern.search(text):
            offenders.append(path.relative_to(REPO_ROOT).as_posix())
    assert offenders == [], "tests default DATABASE_URL to a shared database: " + ", ".join(
        offenders
    )
