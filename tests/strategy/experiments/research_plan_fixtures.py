"""Hand-built ResearchPlan fixtures for the R2 contract tests.

Every expectation in these tests is hand-computed from the contract text, not
derived by calling the production code (Noos verification-boundary §5): the
canonical JSON strings and SHA-256 digests below are written out literally and
hashed with ``hashlib`` inside the tests.
"""

from __future__ import annotations

import copy
from typing import Any

UNIVERSE_HASH = "a" * 64
MARKET_HASH = "b" * 64
FEATURE_HASH_PERIOD_5 = "c" * 64
FEATURE_HASH_PERIOD_10 = "d" * 64
EVAL_CONFIG_HASH = "e" * 64
BACKTEST_CONFIG_HASH = "f" * 64
POLICY_HASH = "0" * 64
CODE_SHA = "1" * 40


def plan_mapping(**overrides: Any) -> dict[str, Any]:
    """A complete, valid schema-1 ResearchPlan as a plain mapping."""
    plan: dict[str, Any] = {
        "schema_version": "1",
        "research": {
            "experiment_id": "exp-zscore-period",
            "research_question": "Does the z-score lookback period change ranking quality?",
            "hypothesis": "Shorter periods decay faster; period 5 underperforms period 20 net of costs.",
            "definition_version": "1",
        },
        "universe": {
            "definition_id": "a-share-common-stocks",
            "definition_version": "1",
            "dataset_id": "989b7b27-7bb7-404f-b636-81d05b8e2d7f",
            "content_hash": UNIVERSE_HASH,
            "temporal_semantics": "valid_time",
        },
        "date_scope": {
            "signal_start": "2024-01-02",
            "signal_end": "2024-06-28",
            "warmup_days": 130,
            "maturity_rule": "trading_days_per_horizon",
            "maturity_horizons": [1, 5, 10, 20],
            "observation_start": "2024-01-02",
            "observation_end": "2024-08-27",
        },
        "market_data": [
            {
                "product": "market.daily_bar_hfq",
                "identity": MARKET_HASH,
                "adjustment_method": "HFQ",
                "range_start": "2023-06-01",
                "range_end": "2024-08-27",
            }
        ],
        "features": [
            {
                "name": "close_zscore",
                "formula_version": "zscore-v2",
                "period": 5,
                "product": "indicators.listing_zscore",
                "input_products": ["market.daily_bar_hfq"],
            }
        ],
        "research_policy": {
            "layer": "strategy_research_policy",
            "policy_id": "st-policy-v2:exclude-on-signal-date",
            "policy_version": "st-policy-v2",
            "policy_sha256": POLICY_HASH,
        },
        "evaluation": {
            "paths": [
                {
                    "path": "signal_evaluation",
                    "config_sha256": EVAL_CONFIG_HASH,
                    "horizons": [1, 5, 10, 20],
                    "reference_price": "decision_close",
                    "maturity_rule": "trading_days_per_horizon",
                },
                {
                    "path": "portfolio_backtest",
                    "config_sha256": BACKTEST_CONFIG_HASH,
                },
            ]
        },
        "validation": {
            "train_start": "2023-01-03",
            "train_end": "2023-12-29",
            "verification_start": "2024-01-02",
            "verification_end": "2024-06-28",
            "holdout_start": "2024-07-01",
            "holdout_end": "2024-12-31",
            "multiple_testing_strategy": "declared_none_exploratory_only",
        },
        "comparison": {
            "controlled_variables": [
                {
                    "name": "period",
                    "field_path": "features[].period",
                    "allowed_values": [5, 10, 20, 40, 60, 120],
                }
            ]
        },
        "strategy_identity": {
            "plugin_id": "zscore-topn",
            "plugin_version": "1.4.0",
            "code_sha": CODE_SHA,
        },
    }
    for key, value in overrides.items():
        plan[key] = copy.deepcopy(value)
    return plan


def variant_plan(period: int, feature_hash: str) -> dict[str, Any]:
    """The same plan with one declared controlled variable changed."""
    plan = plan_mapping()
    plan["features"][0]["period"] = period
    plan["_feature_identity"] = feature_hash  # stripped by callers; documents intent
    plan.pop("_feature_identity")
    return plan
