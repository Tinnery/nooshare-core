"""The integration database gate: explicit DSN or no run; shared DB refused.

These are the attack cases behind the claim "integration tests never run
against nooshare_dev / nooshare_stable": a shared DSN fails every test, a
missing DSN skips (or fails under ``BACKTEST_REQUIRE_DB=1``), and no module
under ``tests/integration`` carries a default DSN or a shared database name.
"""

from __future__ import annotations

import pytest

from tests.backtest.integration import conftest as gate


def test_database_name_is_read_from_url_and_key_value_dsns() -> None:
    assert gate.database_name("postgresql://travis@127.0.0.1:5432/backtest_ci") == "backtest_ci"
    assert gate.database_name("postgresql:///backtest_it_1?host=127.0.0.1") == "backtest_it_1"
    assert gate.database_name("host=127.0.0.1 dbname=backtest_it_2 user=travis") == "backtest_it_2"
    assert gate.database_name("postgresql://travis@127.0.0.1:5432/noo%20share") == "noo share"


@pytest.mark.parametrize("name", sorted(gate.SHARED_DATABASE_NAMES))
def test_every_shared_database_name_is_refused(name: str) -> None:
    reason = gate.shared_database_refusal(f"postgresql://u@h:5432/{name}")
    assert reason is not None and name in reason and "disposable" in reason
    reason = gate.shared_database_refusal(f"host=h dbname={name}")
    assert reason is not None


def test_a_disposable_database_is_not_refused() -> None:
    assert gate.shared_database_refusal("postgresql://u@h:5432/backtest_ci") is None
    assert gate.shared_database_refusal("postgresql://u@h:5432/backtest_it_abc") is None


def _run_fixture(monkeypatch, *, db_url, refusal, require_db, ready):
    monkeypatch.setattr(gate, "DB_URL", db_url)
    monkeypatch.setattr(gate, "_REFUSAL", refusal)
    monkeypatch.setattr(gate, "REQUIRE_DB", require_db)
    monkeypatch.setattr(gate, "database_ready", lambda url=db_url or "": ready)
    return gate.require_database.__wrapped__()


def test_shared_database_fails_regardless_of_require_db(monkeypatch) -> None:
    url = "postgresql://travis@127.0.0.1:5432/nooshare_dev"
    refusal = gate.shared_database_refusal(url)
    assert refusal is not None
    for require_db in (False, True):
        with pytest.raises(pytest.fail.Exception, match="refusing to run integration tests"):
            _run_fixture(
                monkeypatch, db_url=url, refusal=refusal, require_db=require_db, ready=True
            )


def test_missing_database_skips_locally_and_fails_under_require_db(monkeypatch) -> None:
    with pytest.raises(pytest.skip.Exception, match="no integration database configured"):
        _run_fixture(monkeypatch, db_url=None, refusal=None, require_db=False, ready=False)
    with pytest.raises(pytest.fail.Exception, match="BACKTEST_REQUIRE_DB=1"):
        _run_fixture(monkeypatch, db_url=None, refusal=None, require_db=True, ready=False)


def test_unreachable_database_skips_or_fails_and_ready_database_is_returned(monkeypatch) -> None:
    url = "postgresql://travis@127.0.0.1:5432/backtest_it_x"
    with pytest.raises(pytest.skip.Exception, match="not available"):
        _run_fixture(monkeypatch, db_url=url, refusal=None, require_db=False, ready=False)
    with pytest.raises(pytest.fail.Exception, match="must not pass by skipping"):
        _run_fixture(monkeypatch, db_url=url, refusal=None, require_db=True, ready=False)
    assert _run_fixture(monkeypatch, db_url=url, refusal=None, require_db=True, ready=True) == url


def test_no_integration_module_carries_a_default_or_shared_dsn() -> None:
    import re
    from pathlib import Path

    import tests.backtest.integration as integration_pkg

    root = Path(integration_pkg.__file__).parent
    offenders: list[str] = []
    for path in sorted(root.glob("*.py")):
        text = path.read_text()
        if path.name == "conftest.py":
            # The only place a shared name may appear: the refusal list itself.
            assert "nooshare_dev" in text and "SHARED_DATABASE_NAMES" in text
            offenders += (
                [f"{path.name}: default DSN"]
                if re.search(r'environ\.get\("DATABASE_URL",\s*"', text)
                else []
            )
            continue
        if "nooshare_dev" in text or "nooshare_stable" in text:
            offenders.append(f"{path.name}: shared database name")
        if re.search(r'os\.environ\.get\("DATABASE_URL",\s*"[^"]+"', text):
            offenders.append(f"{path.name}: default DATABASE_URL")
    assert offenders == [], offenders
