from __future__ import annotations

import json

from nooshare_core.warehouse.repositories.read_diagnostics import (
    emit_read_diagnostic,
)


def test_read_diagnostics_are_disabled_by_default(monkeypatch, capsys):
    monkeypatch.delenv("NOOSHARE_PG_READ_DIAGNOSTICS", raising=False)

    emit_read_diagnostic("test_event", listing_count=100)

    assert capsys.readouterr().out == ""


def test_read_diagnostics_emit_structured_machine_readable_events(monkeypatch, capsys):
    monkeypatch.setenv("NOOSHARE_PG_READ_DIAGNOSTICS", "1")

    emit_read_diagnostic(
        "market_batch_completed",
        backend_pid=123,
        listing_count=100,
        row_count=25000,
        elapsed_ms=12.5,
    )

    output = capsys.readouterr().out.strip()
    assert output.startswith("NOOSHARE_PG_READ_DIAGNOSTIC=")
    payload = json.loads(output.split("=", 1)[1])
    assert payload == {
        "event": "market_batch_completed",
        "backend_pid": 123,
        "listing_count": 100,
        "row_count": 25000,
        "elapsed_ms": 12.5,
    }
