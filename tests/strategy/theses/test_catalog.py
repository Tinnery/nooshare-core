"""Static Thesis catalog: deterministic resolution, no registry machinery.

The catalog is the only place a PLUGIN_ID becomes an implementation, so its
guarantees are the CLI's guarantees: an unknown id fails at parse time, a spec
cannot disagree with the thesis it builds, and the table is ordered by
declaration rather than by dict luck.
"""

from __future__ import annotations

import json

import pytest

from nooshare_core.strategy.theses import catalog
from nooshare_core.strategy.theses.catalog import ThesisSpec, thesis_ids
from nooshare_core.strategy.theses.change_point_onset.params import ChangePointOnsetParams
from nooshare_core.strategy.theses.zscore_activity_price.params import ZScoreActivityPriceParams
from nooshare_core.strategy.theses.first_volume.params import FirstVolumeParams
from nooshare_core.strategy.theses.sma.params import SmaCrossParams
from nooshare_core.strategy.theses.zscore.params import ZScoreParams
from nooshare_core.strategy.theses.zscore_topn.params import ZScoreTopNParams


def test_catalog_is_a_literal_in_declaration_order():
    assert thesis_ids() == (
        "sma-cross",
        "zscore",
        "zscore-topn",
        "change-point-onset",
        "zscore-activity-price",
        "first-volume",
    )
    assert list(catalog.CATALOG) == list(thesis_ids())


def test_every_entry_resolves_and_builds_a_matching_thesis():
    for plugin_id in thesis_ids():
        spec = catalog.resolve(plugin_id)
        assert spec.plugin_id == plugin_id
        thesis = spec.create("srun-catalog", spec.params_type())
        assert thesis.plugin_id() == spec.plugin_id
        assert thesis.plugin_version() == spec.plugin_version
        assert thesis.NAME == spec.name
        assert thesis.strategy_run_id == "srun-catalog"


def test_unknown_thesis_lists_the_valid_ids():
    with pytest.raises(ValueError, match="unknown thesis") as excinfo:
        catalog.resolve("momentum-200")
    message = str(excinfo.value)
    for plugin_id in thesis_ids():
        assert plugin_id in message


def test_duplicate_plugin_id_is_refused_at_import_time():
    spec = catalog.CATALOG["sma-cross"]
    with pytest.raises(RuntimeError, match="duplicate PLUGIN_ID"):
        catalog._build_catalog((spec, spec))


def test_a_spec_that_lies_about_its_implementation_is_refused():
    lying = ThesisSpec(
        plugin_id="not-what-it-builds",
        name="Lying",
        plugin_version="9.9.9",
        input_mode="market",
        produces_exits=True,
        params_type=SmaCrossParams,
        factory=catalog.CATALOG["sma-cross"].factory,
    )
    with pytest.raises(ValueError, match="catalog says"):
        lying.create("srun-x", SmaCrossParams())


def test_wrong_params_type_is_refused():
    spec = catalog.resolve("zscore-topn")
    with pytest.raises(TypeError, match="expects ZScoreTopNParams"):
        spec.create("srun-x", SmaCrossParams())


@pytest.mark.parametrize(
    "plugin_id, params_type, input_mode, produces_exits",
    [
        ("sma-cross", SmaCrossParams, "market", True),
        ("zscore", ZScoreParams, "feature", False),
        ("zscore-topn", ZScoreTopNParams, "feature", True),
        ("change-point-onset", ChangePointOnsetParams, "feature", False),
        ("zscore-activity-price", ZScoreActivityPriceParams, "feature", False),
        ("first-volume", FirstVolumeParams, "market", False),
    ],
)
def test_declared_capabilities(plugin_id, params_type, input_mode, produces_exits):
    spec = catalog.resolve(plugin_id)
    assert spec.params_type is params_type
    assert spec.input_mode == input_mode
    assert spec.produces_exits is produces_exits


def test_describe_is_json_serialisable_and_names_the_params():
    described = catalog.describe()
    text = json.dumps(described)  # must not raise
    assert len(described) == len(thesis_ids())

    topn = next(item for item in described if item["plugin_id"] == "zscore-topn")
    # The complete schema v3 parameter set, in the catalog's sorted order.
    assert topn["params"] == [
        "cooldown_days",
        "entry_threshold",
        "hold_days",
        "max_positions",
        "period",
        "stop_loss_pct",
        "top_n",
        "verification_window_days",
        "zscore_type",
    ]
    assert topn["param_schema_version"] == "3"
    assert json.loads(text)[2]["plugin_id"] == "zscore-topn"
