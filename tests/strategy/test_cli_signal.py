"""CLI contract: ``strategy signal generate`` / ``strategy signal list``.

The CLI only parses, constructs, calls and reports, so these tests drive it
through Typer's runner and assert two things: what it accepts, and that every
refusal happens BEFORE anything is written. ``--dry-run`` is pointed at an
unreachable database on purpose — if the dry-run path connected, these tests
would hang or fail instead of passing.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import date

import pytest
from nooshare_core.backtest.historical_runtime.universe import Universe
from typer.main import get_command
from typer.testing import CliRunner

from nooshare_core.strategy import cli
from nooshare_core.strategy.cli import app
from nooshare_core.strategy.infrastructure.feature_reader import CHANGE_POINT_PRODUCT
from nooshare_core.strategy.theses import catalog

runner = CliRunner()

UNREACHABLE = "postgresql://nouser@127.0.0.1:1/none"
L1 = str(uuid.UUID(int=1))
L2 = str(uuid.UUID(int=2))


def _universe_file(tmp_path, listing_ids=None, **extra) -> str:
    payload = {"listing_ids": [L1, L2] if listing_ids is None else listing_ids}
    payload.update(extra)
    path = tmp_path / "universe.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def _feature_identity_args(spec) -> list[str]:
    """Supply one deterministic immutable identity for catalog dry-run planning."""
    params = spec.params_type()
    universe = Universe.of([L1, L2])
    start_date = date(2024, 1, 2)
    end_date = date(2024, 1, 31)

    request_set_factory = getattr(params, "feature_request_set", None)
    if callable(request_set_factory):
        request_set = request_set_factory(universe, start_date, end_date)
        requests = () if request_set is None else request_set.requests
    else:
        request_factory = getattr(params, "feature_request", None)
        request = (
            None
            if not callable(request_factory)
            else request_factory(universe, start_date, end_date)
        )
        requests = () if request is None else (request,)

    if not any(item.product == CHANGE_POINT_PRODUCT for item in requests):
        return []
    return [
        "--feature-producer-run-id",
        "00000000-0000-4000-8000-000000000123",
        "--feature-version",
        "cpo-feature-v1",
        "--feature-source-fingerprint",
        "a" * 64,
    ]


def _generate(*args, universe=None, db_url=UNREACHABLE):
    return runner.invoke(
        app,
        [
            "signal",
            "generate",
            "--universe-file",
            universe,
            "--start",
            "2024-01-02",
            "--end",
            "2024-01-31",
            "--db-url",
            db_url,
            "--st-policy",
            "st-policy-v2:include-control",
            *args,
        ],
    )


# --- catalog ---------------------------------------------------------------


def test_signal_list_reports_the_static_catalog():
    result = runner.invoke(app, ["signal", "list"])
    assert result.exit_code == 0
    described = json.loads(result.stdout)
    assert [item["plugin_id"] for item in described] == list(catalog.thesis_ids())
    topn = next(item for item in described if item["plugin_id"] == "zscore-topn")
    assert topn["produces_exits"] is True
    assert "cooldown_days" in topn["params"]


def _plain(text: str) -> str:
    """Strip Typer/Rich ANSI styling so help assertions are terminal-independent."""
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def test_help_documents_the_contract():
    result = runner.invoke(app, ["signal", "generate", "--help"])
    assert result.exit_code == 0
    output = _plain(result.stdout)
    for flag in (
        "--thesis",
        "--variant-id",
        "--universe-file",
        "--universe-dataset",
        "--history-strategy-run",
        "--start",
        "--end",
        "--param",
        "--warmup-days",
        "--exit-policy",
        "--st-policy",
        "--dry-run",
    ):
        assert flag in output


def test_generate_command_registers_exact_cpo_identity_options():
    # Inspect Click's parsed command metadata rather than Rich's rendered table:
    # long option names may be ellipsized at the current terminal width.
    command = get_command(app)
    signal_group = command.commands["signal"]
    generate_command = signal_group.commands["generate"]
    registered_options = {
        option
        for parameter in generate_command.params
        for option in getattr(parameter, "opts", ())
    }
    assert {
        "--feature-producer-run-id",
        "--feature-version",
        "--feature-source-fingerprint",
    }.issubset(registered_options)


def test_top_level_help_routes_to_both_universe_modes():
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "signal" in result.stdout
    assert "universe" in result.stdout
    assert "experiment" in result.stdout
    assert "Universe datasets" in result.stdout


# --- dry run ---------------------------------------------------------------


def test_dry_run_reports_the_manifest_and_never_touches_the_database(tmp_path):
    result = _generate(
        "--thesis",
        "sma-cross",
        "--param",
        "short_window=2",
        "--param",
        "long_window=3",
        "--dry-run",
        universe=_universe_file(tmp_path),
    )
    assert result.exit_code == 0, result.stdout
    plan = json.loads(result.stdout)

    assert plan["dry_run"] is True and plan["persisted"] is False
    assert plan["thesis"]["plugin_id"] == "sma-cross"
    assert plan["params"] == {"short_window": 2, "long_window": 3}
    assert plan["universe"]["listing_ids"] == sorted([L1, L2])
    assert plan["universe"]["content_hash"] == Universe.of([L1, L2]).content_hash()
    assert plan["universe"]["source"] == "legacy_static"
    assert plan["universe_source"] == "legacy_static"
    assert plan["universe_dataset_id"] is None
    assert plan["universe_coverage"]["coverage_start_date"] is None
    assert plan["universe_coverage"]["coverage_end_date"] is None
    assert plan["universe_coverage"]["warmup_coverage_checked"] is False
    assert plan["feature_request"] is None
    assert plan["strategy_run_id"].startswith("srun-")
    assert len(plan["params_sha256"]) == 64


def test_dry_run_of_a_feature_thesis_declares_its_feature_input(tmp_path):
    result = _generate(
        "--thesis",
        "zscore-topn",
        "--param",
        'zscore_type="volume"',
        "--param",
        "period=5",
        "--param",
        "top_n=3",
        "--exit-policy",
        "hold-to-end",
        "--dry-run",
        universe=_universe_file(tmp_path),
    )
    assert result.exit_code == 0, result.stdout
    plan = json.loads(result.stdout)
    assert plan["feature_request"] == {
        "product": "indicators.listing_zscore",
        "column": "volume_zscore",
        "period": 5,
        "listing_count": 2,
        "start_date": "2024-01-02",
        "end_date": "2024-01-31",
    }


# --- usage errors (exit 2) -------------------------------------------------


def test_unknown_thesis_is_a_usage_error(tmp_path):
    result = _generate("--thesis", "momentum-200", "--dry-run", universe=_universe_file(tmp_path))
    assert result.exit_code == 2
    assert "unknown thesis" in result.output


def test_unknown_parameter_is_a_usage_error(tmp_path):
    result = _generate(
        "--thesis", "sma-cross", "--param", "short_window=2", "--param", "longg=3",
        "--dry-run", universe=_universe_file(tmp_path),
    )
    assert result.exit_code == 2
    assert "unknown parameter" in result.output


def test_a_wrongly_typed_parameter_is_a_usage_error(tmp_path):
    result = _generate(
        "--thesis", "sma-cross", "--param", 'short_window="2"', "--param", "long_window=3",
        "--dry-run", universe=_universe_file(tmp_path),
    )
    assert result.exit_code == 2
    assert "integers" in result.output


def test_param_must_be_key_equals_json(tmp_path):
    universe = _universe_file(tmp_path)
    for bad in ("short_window", "=2", "short_window=not-json"):
        result = _generate("--thesis", "sma-cross", "--param", bad, "--dry-run", universe=universe)
        assert result.exit_code == 2, bad


def test_a_repeated_param_is_refused(tmp_path):
    result = _generate(
        "--thesis", "sma-cross", "--param", "short_window=2", "--param", "short_window=3",
        "--dry-run", universe=_universe_file(tmp_path),
    )
    assert result.exit_code == 2
    assert "twice" in result.output


def test_universe_file_must_be_exactly_listing_ids(tmp_path):
    with_extra = _universe_file(tmp_path, tag="oops")
    result = _generate("--thesis", "sma-cross", "--dry-run", universe=with_extra)
    assert result.exit_code == 2
    assert "listing_ids" in result.output


def test_universe_members_must_be_listing_uuids(tmp_path):
    result = _generate(
        "--thesis", "sma-cross", "--dry-run", universe=_universe_file(tmp_path, ["sh600004"])
    )
    assert result.exit_code == 2
    assert "Marketdata Listing UUID" in result.output


def test_universe_file_and_dataset_are_mutually_exclusive(tmp_path):
    result = runner.invoke(
        app,
        [
            "signal", "generate", "--thesis", "sma-cross",
            "--st-policy", "st-policy-v2:include-control",
            "--universe-file", _universe_file(tmp_path),
            "--universe-dataset", str(uuid.UUID(int=7)),
            "--start", "2024-01-02", "--end", "2024-01-31", "--dry-run",
        ],
    )
    assert result.exit_code == 2
    assert "exactly one universe input" in result.output


def test_a_missing_universe_input_is_a_usage_error():
    result = runner.invoke(
        app,
        [
            "signal", "generate", "--thesis", "sma-cross",
            "--st-policy", "st-policy-v2:include-control",
            "--start", "2024-01-02", "--end", "2024-01-31", "--dry-run",
        ],
    )
    assert result.exit_code == 2
    assert "exactly one universe input" in result.output


def test_a_malformed_universe_dataset_id_is_a_usage_error():
    result = runner.invoke(
        app,
        [
            "signal", "generate", "--thesis", "sma-cross",
            "--st-policy", "st-policy-v2:include-control",
            "--universe-dataset", "not-a-uuid",
            "--start", "2024-01-02", "--end", "2024-01-31", "--dry-run",
        ],
    )
    assert result.exit_code == 2
    assert "not a UUID" in result.output


def test_an_empty_universe_is_refused(tmp_path):
    result = _generate(
        "--thesis", "sma-cross", "--dry-run", universe=_universe_file(tmp_path, [])
    )
    assert result.exit_code == 2


def test_a_missing_universe_file_is_a_usage_error(tmp_path):
    result = _generate(
        "--thesis", "sma-cross", "--dry-run", universe=str(tmp_path / "absent.json")
    )
    assert result.exit_code == 2
    assert "not found" in result.output


def test_an_invalid_date_is_a_usage_error(tmp_path):
    result = runner.invoke(
        app,
        [
            "signal", "generate", "--thesis", "sma-cross",
            "--st-policy", "st-policy-v2:include-control",
            "--universe-file", _universe_file(tmp_path),
            "--start", "2024-13-45", "--end", "2024-01-31", "--dry-run",
        ],
    )
    assert result.exit_code != 0


# --- preflight refusals (exit 3) ------------------------------------------


def test_an_entry_only_thesis_needs_an_explicit_exit_policy(tmp_path):
    result = _generate(
        "--thesis", "zscore", "--dry-run", universe=_universe_file(tmp_path)
    )
    assert result.exit_code == 3
    assert "--exit-policy" in result.output


def test_an_unknown_exit_policy_is_refused(tmp_path):
    result = _generate(
        "--thesis", "zscore-topn", "--exit-policy", "take-profit-10", "--dry-run",
        universe=_universe_file(tmp_path),
    )
    assert result.exit_code == 3
    assert "unknown exit policy" in result.output


def test_an_inverted_window_is_refused(tmp_path):
    result = runner.invoke(
        app,
        [
            "signal", "generate", "--thesis", "sma-cross",
            "--st-policy", "st-policy-v2:include-control",
            "--universe-file", _universe_file(tmp_path),
            "--start", "2024-06-28", "--end", "2024-01-02", "--dry-run",
        ],
    )
    assert result.exit_code == 3
    assert "after end_date" in result.output


@pytest.mark.parametrize("thesis_id", list(catalog.thesis_ids()))
def test_every_catalog_entry_can_be_planned(tmp_path, thesis_id):
    """No catalog entry is a dead listing: each one plans end to end."""
    spec = catalog.resolve(thesis_id)
    args = ["--thesis", thesis_id, "--dry-run"]
    if not spec.produces_exits:
        args += ["--exit-policy", "hold-to-end"]
    identity_args = _feature_identity_args(spec)
    args += identity_args
    result = _generate(*args, universe=_universe_file(tmp_path))
    assert result.exit_code == 0, result.output
    plan = json.loads(result.stdout)
    assert plan["thesis"]["plugin_id"] == thesis_id
    if identity_args:
        canonical = json.dumps(plan["feature_request"], sort_keys=True)
        assert "00000000-0000-4000-8000-000000000123" in canonical
        assert "cpo-feature-v1" in canonical
        assert "a" * 64 in canonical


def test_variant_only_dry_run_does_not_require_a_thesis_id(tmp_path, monkeypatch):
    captured = {}

    def fake_plan(request):
        captured["request"] = request
        return type(
            "Plan",
            (),
            {"to_dict": lambda self: {
                "dry_run": True,
                "persisted": False,
                "experiment_id": "exp-cli",
                "variant_id": request.variant_id,
                "thesis": {"plugin_id": "zscore-topn", "plugin_version": "1.0.0"},
            }},
        )()

    monkeypatch.setattr(cli, "plan_signal_run", fake_plan)
    result = runner.invoke(
        app,
        [
            "signal", "generate",
            "--st-policy", "st-policy-v2:include-control",
            "--variant-id", "var-cli",
            "--universe-file", _universe_file(tmp_path),
            "--start", "2024-01-02",
            "--end", "2024-01-31",
            "--db-url", UNREACHABLE,
            "--dry-run",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["variant_id"] == "var-cli"
    assert captured["request"].thesis_id is None
    assert captured["request"].variant_id == "var-cli"
    assert captured["request"].params == {}


def test_variant_only_dry_run_rejects_parameter_override_before_database(tmp_path):
    result = runner.invoke(
        app,
        [
            "signal", "generate",
            "--st-policy", "st-policy-v2:include-control",
            "--variant-id", "var-cli",
            "--param", "top_n=5",
            "--universe-file", _universe_file(tmp_path),
            "--start", "2024-01-02",
            "--end", "2024-01-31",
            "--db-url", UNREACHABLE,
            "--dry-run",
        ],
    )
    assert result.exit_code == 2
    assert "--variant-id" in result.output and "--param" in result.output


def test_experiment_command_tree_is_registered():
    experiment = runner.invoke(app, ["experiment", "--help"])
    assert experiment.exit_code == 0
    assert "create" in experiment.stdout and "variant" in experiment.stdout
    variant = runner.invoke(app, ["experiment", "variant", "--help"])
    assert variant.exit_code == 0
    for command in ("create", "list", "show"):
        assert command in variant.stdout

