"""strategy_lab domain ORM models (logical owner: nooshare-strategy).

Physical DDL authority: nooshare-warehouse. Modeled scope: StrategyRun / Signal
Dataset (the P0 provider contract) and UniverseDataset / UniverseMembership (the
historical universe artifact). The legacy strategy_lab.* tables (experiment,
run_package, run_order, ...) are NOT modeled here; they predate that contract and
are left untouched (no destructive migration of existing research data).
"""

from nooshare_core.warehouse.schema.strategy_lab.experiment_definition import ExperimentDefinition
from nooshare_core.warehouse.schema.strategy_lab.experiment_variant_definition import (
    ExperimentVariantDefinition,
)
from nooshare_core.warehouse.schema.strategy_lab.signal_dataset import SignalDatasetRow
from nooshare_core.warehouse.schema.strategy_lab.signal_selection import (
    SignalSelectionDay,
    SignalSelectionRow,
)
from nooshare_core.warehouse.schema.strategy_lab.strategy_run import StrategyRun
from nooshare_core.warehouse.schema.strategy_lab.universe_dataset import UniverseDatasetHeader
from nooshare_core.warehouse.schema.strategy_lab.universe_membership import (
    UniverseMembershipRow,
)

__all__ = [
    "ExperimentDefinition",
    "ExperimentVariantDefinition",
    "StrategyRun",
    "SignalDatasetRow",
    "SignalSelectionDay",
    "SignalSelectionRow",
    "UniverseDatasetHeader",
    "UniverseMembershipRow",
]
