"""Thesis base: identity only, no framework.

The base class deliberately declares nothing but NAME / PLUGIN_ID /
PLUGIN_VERSION plus the two Protocol accessors. These tests pin that boundary:
identity comes from the class, a run id is mandatory, and the parameter
snapshot digest is stable regardless of dict ordering (it ends up on the
StrategyRun, so an unstable digest would make replays look different).
"""

from __future__ import annotations

import pytest

from nooshare_core.strategy.theses.thesis import (
    Thesis,
    canonical_json,
    params_sha256,
)


class _SampleThesis(Thesis):
    NAME = "Sample"
    PLUGIN_ID = "sample"
    PLUGIN_VERSION = "0.1.0"


def test_identity_comes_from_the_class_variables():
    thesis = _SampleThesis("srun-1")
    assert thesis.NAME == "Sample"
    assert thesis.plugin_id() == "sample"
    assert thesis.plugin_version() == "0.1.0"
    assert thesis.strategy_run_id == "srun-1"


@pytest.mark.parametrize("bad", ["", "   ", None])
def test_a_run_identity_is_mandatory(bad):
    with pytest.raises(ValueError, match="strategy_run_id is required"):
        _SampleThesis(bad)


def test_the_base_does_not_invent_a_signal_rule():
    with pytest.raises(NotImplementedError):
        _SampleThesis("srun-1").generate_signals(None)  # type: ignore[arg-type]


def test_parameter_digest_is_key_order_independent():
    first = params_sha256({"top_n": 10, "period": 20, "threshold": 2.0})
    second = params_sha256({"threshold": 2.0, "period": 20, "top_n": 10})
    assert first == second
    assert len(first) == 64


def test_parameter_digest_separates_every_value():
    base = params_sha256({"top_n": 10, "period": 20})
    assert params_sha256({"top_n": 11, "period": 20}) != base
    assert params_sha256({"top_n": 10, "period": 5}) != base
    assert params_sha256({"top_n": 10}) != base


def test_canonical_json_has_no_whitespace_and_keeps_unicode():
    assert canonical_json({"b": 1, "a": "冷却"}) == '{"a":"冷却","b":1}'
