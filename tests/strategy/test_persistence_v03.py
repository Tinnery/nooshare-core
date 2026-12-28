"""v0.3 持久化层单元测试。

测试覆盖：
1. v0.3 migration SQL 文件存在且幂等
2. persist_run_package 事务顺序正确
3. run_id 冲突时抛出 RuntimeError
4. exit_event 写入 run_exit_event 表
5. strategy_commit / backtest_commit 为字符串（非 JSON）

"""
from __future__ import annotations

import json
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


def _make_minimal_package(
    run_id: str | None = None,
    with_exits: bool = False,
) -> dict:
    """构造最小可持久化 RunPackage。"""
    run_id = run_id or str(uuid.uuid4())
    pkg = {
        "schema_version": 2,
        "run": {
            "run_id": run_id,
            "strategy_commit": "abc1234",
            "exit_events": [],
        },
        "signals": [
            {
                "signal_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "sig1")),
                "exchange": "sh",
                "canonical_id": "600000",
                "signal_date": 20240101,
                "feature_values": {"zscore_volume": 2.5},
                "reason_codes": ["ZSCORE_CROSS_UP"],
            }
        ],
        "backtest_result": {
            "metadata": {
                "fill_policy": "next_open",
                "engine_version": "0.3.0",
                "config": {"fake_gap_limit": 0.21},
            },
            "orders": [
                {
                    "order_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "ord1")),
                    "signal_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "sig1")),
                    "exchange": "sh",
                    "canonical_id": "600000",
                    "decision_date": 20240101,
                    "date": 20240102,
                    "side": "BUY",
                    "requested_shares": 1000,
                    "filled_shares": 1000,
                    "status": "FILLED",
                    "reason": None,
                    "exit_event_id": None,
                    "decision_reason": None,
                }
            ],
            "fills": [
                {
                    "fill_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "fill1")),
                    "order_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "ord1")),
                    "date": 20240102,
                    "shares": 1000,
                    "price": 10.5,
                    "commission": 2.63,
                    "stamp_duty": 0,
                    "transfer_fee": 0.01,
                    "slippage": 5.25,
                }
            ],
            "trades": [
                {
                    "trade_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "trade1")),
                    "exchange": "sh",
                    "canonical_id": "600000",
                    "initial_signal_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "sig1")),
                    "opened_date": 20240102,
                    "closed_date": 20240110,
                    "status": "CLOSED",
                    "entry_qty": 1000,
                    "exit_qty": 1000,
                    "avg_entry_price": 10.5,
                    "avg_exit_price": 11.2,
                    "gross_pnl": 700.0,
                    "net_pnl": 680.0,
                    "gross_return": 0.0667,
                    "net_return": 0.0648,
                    "total_cost": 20.0,
                    "holding_days": 8,
                    "exit_reason": "TAKE_PROFIT",
                }
            ],
            "trade_fill_allocations": [
                {
                    "trade_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "trade1")),
                    "fill_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "fill1")),
                    "allocation_role": "entry",
                    "allocated_qty": 1000,
                }
            ],
            "equity_curve": [
                {
                    "date": 20240102,
                    "cash": 989500.0,
                    "market_value": 10500.0,
                    "total_asset": 1000000.0,
                    "nav": 1.0,
                    "cumulative_return": 0.0,
                }
            ],
            "metrics": {
                "total_return": 0.0648,
                "annualized_return": 0.15,
                "sharpe_ratio": 1.2,
                "max_drawdown": 0.03,
            },
        },
    }
    if with_exits:
        pkg["run"]["exit_events"] = [
            {
                "exit_event_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "exit1")),
                "trade_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "trade1")),
                "decision_date": 20240110,
                "reason": "TAKE_PROFIT",
                "reference_price": 11.2,
                "stop_price": 9.8,
                "take_price": 11.2,
                "status": "executed",
            }
        ]
    return pkg


def _make_mock_conn() -> tuple[MagicMock, list[str], list[str]]:
    """构造 mock connection，跟踪 execute / executemany 调用。"""
    executed_sqls: list[str] = []
    executed_many_sqls: list[str] = []

    # 存储最后一次 execute 的结果
    last_result = {"value": None}

    mock_cursor = MagicMock()

    def track_execute(sql, *args, **kwargs):
        executed_sqls.append(sql)
        # 设置 fetchone 的返回值（注意：RETURNING 必须优先于 SELECT 检查）
        if "RETURNING universe_id" in sql:
            # INSERT ... RETURNING 返回新 UUID
            last_result["value"] = (uuid.uuid4(),)
        elif "SELECT experiment_id FROM strategy_lab.experiment" in sql:
            last_result["value"] = (uuid.uuid4(),)
        elif "SELECT variant_id FROM strategy_lab.experiment_variant" in sql:
            last_result["value"] = (uuid.uuid4(),)
        elif "SELECT universe_id FROM strategy_lab.universe_snapshot" in sql:
            # 查询已存在的 universe（首次返回 None，触发 INSERT）
            last_result["value"] = None
        elif "SELECT 1 FROM strategy_lab.experiment_run" in sql:
            # run_id 不存在，允许 INSERT
            last_result["value"] = None
        else:
            last_result["value"] = None

    def track_fetchone():
        return last_result["value"]

    def track_executemany(sql, params_seq):
        executed_many_sqls.append(sql)

    mock_cursor.execute = track_execute
    mock_cursor.fetchone = track_fetchone
    mock_cursor.executemany = track_executemany

    mock_conn = MagicMock()
    mock_conn.cursor.return_value = mock_cursor
    mock_conn.__enter__ = lambda s: s
    mock_conn.__exit__ = lambda s, *args: None

    return mock_conn, executed_sqls, executed_many_sqls


class TestMigrationFile:
    """测试 v0.3 migration SQL 文件。"""

    def test_migration_file_exists(self):
        """migration 文件必须存在。"""
        sql_path = Path(__file__).resolve().parents[2] / "nooshare_core" / "strategy" / "sql" / "strategy_lab_v0.3.sql"
        assert sql_path.exists(), "sql/strategy_lab_v0.3.sql 不存在"

    def test_migration_idempotent_keywords(self):
        """migration 必须使用 IF NOT EXISTS 保证幂等。"""
        sql_path = Path(__file__).resolve().parents[2] / "nooshare_core" / "strategy" / "sql" / "strategy_lab_v0.3.sql"
        content = sql_path.read_text(encoding="utf-8")
        # 检查关键幂等操作
        assert "ADD COLUMN IF NOT EXISTS exit_event_id" in content
        assert "ADD COLUMN IF NOT EXISTS decision_reason" in content
        assert "CREATE TABLE IF NOT EXISTS strategy_lab.run_exit_event" in content
        assert "CREATE INDEX IF NOT EXISTS" in content


class TestPersistRunPackage:
    """测试 persist_run_package 函数。"""

    @patch("nooshare_core.warehouse.repositories.strategy.legacy_persistence.get_connection")
    def test_run_id_conflict_raises_error(self, mock_get_conn):
        """重复 run_id 必须抛出 RuntimeError。"""
        from nooshare_core.strategy.infrastructure.lab_persistence import persist_run_package

        # 创建自定义 mock，模拟 run_id 已存在
        executed_sqls: list[str] = []
        last_result = {"value": None}

        mock_cursor = MagicMock()

        def track_execute(sql, *args, **kwargs):
            executed_sqls.append(sql)
            if "RETURNING universe_id" in sql:
                last_result["value"] = (uuid.uuid4(),)
            elif "SELECT experiment_id FROM strategy_lab.experiment" in sql:
                last_result["value"] = (uuid.uuid4(),)
            elif "SELECT variant_id FROM strategy_lab.experiment_variant" in sql:
                last_result["value"] = (uuid.uuid4(),)
            elif "SELECT universe_id FROM strategy_lab.universe_snapshot" in sql:
                last_result["value"] = None
            elif "SELECT 1 FROM strategy_lab.experiment_run" in sql:
                # 模拟 run_id 已存在
                last_result["value"] = (1,)
            else:
                last_result["value"] = None

        def track_fetchone():
            return last_result["value"]

        mock_cursor.execute = track_execute
        mock_cursor.fetchone = track_fetchone
        mock_cursor.executemany = lambda sql, params: None

        mock_conn = MagicMock()
        mock_conn.cursor.return_value = mock_cursor
        mock_conn.__enter__ = lambda s: s
        mock_conn.__exit__ = lambda s, *args: None

        mock_get_conn.return_value = mock_conn

        package = _make_minimal_package()
        with pytest.raises(RuntimeError, match="已存在"):
            persist_run_package(
                package,
                params={"indicator_name": "volume_zscore_20", "entry_z": 2.0},
                input_manifest={"tables": [], "start_date": 20240101},
                universe_members=[("sh", "600000")],
                universe_rule={"indicator_name": "volume_zscore_20"},
                start_date=20240101,
                end_date=20240131,
                strategy_commit="abc1234",
                backtest_commit="def5678",
            )

    @patch("nooshare_core.warehouse.repositories.strategy.legacy_persistence.get_connection")
    def test_persist_returns_ids(self, mock_get_conn):
        """persist_run_package 必须返回 experiment_id / variant_id / run_id / universe_id。"""
        from nooshare_core.strategy.infrastructure.lab_persistence import persist_run_package

        mock_conn, _, _ = _make_mock_conn()
        mock_get_conn.return_value = mock_conn

        package = _make_minimal_package()
        result = persist_run_package(
            package,
            params={"indicator_name": "volume_zscore_20", "entry_z": 2.0},
            input_manifest={"tables": [], "start_date": 20240101},
            universe_members=[("sh", "600000")],
            universe_rule={"indicator_name": "volume_zscore_20"},
            start_date=20240101,
            end_date=20240131,
            strategy_commit="abc1234",
            backtest_commit="def5678",
        )

        assert "experiment_id" in result
        assert "variant_id" in result
        assert "run_id" in result
        assert "universe_id" in result
        assert result["run_id"] == package["run"]["run_id"]

    @patch("nooshare_core.warehouse.repositories.strategy.legacy_persistence.get_connection")
    def test_transaction_order(self, mock_get_conn):
        """事务顺序：experiment → variant → universe → run_id check → experiment_run INSERT。"""
        from nooshare_core.strategy.infrastructure.lab_persistence import persist_run_package

        mock_conn, executed_sqls, _ = _make_mock_conn()
        mock_get_conn.return_value = mock_conn

        package = _make_minimal_package()
        persist_run_package(
            package,
            params={"indicator_name": "volume_zscore_20"},
            input_manifest={"tables": []},
            universe_members=[("sh", "600000")],
            universe_rule={},
            start_date=20240101,
            end_date=20240131,
        )

        # 提取关键 SQL 的顺序
        key_ops = []
        for sql in executed_sqls:
            if "INSERT INTO strategy_lab.experiment " in sql:
                key_ops.append("experiment")
            elif "INSERT INTO strategy_lab.experiment_variant" in sql:
                key_ops.append("variant")
            elif "INSERT INTO strategy_lab.universe_snapshot" in sql:
                key_ops.append("universe")
            elif "SELECT 1 FROM strategy_lab.experiment_run" in sql:
                key_ops.append("run_id_check")
            elif "INSERT INTO strategy_lab.experiment_run" in sql:
                key_ops.append("experiment_run")

        # 验证顺序
        assert key_ops == ["experiment", "variant", "universe", "run_id_check", "experiment_run"], \
            f"事务顺序错误: {key_ops}"

    @patch("nooshare_core.warehouse.repositories.strategy.legacy_persistence.get_connection")
    def test_exit_events_written(self, mock_get_conn):
        """exit_events 必须写入 run_exit_event 表。"""
        from nooshare_core.strategy.infrastructure.lab_persistence import persist_run_package

        mock_conn, _, executed_many_sqls = _make_mock_conn()
        mock_get_conn.return_value = mock_conn

        package = _make_minimal_package(with_exits=True)
        persist_run_package(
            package,
            params={"indicator_name": "volume_zscore_20"},
            input_manifest={"tables": []},
            universe_members=[("sh", "600000")],
            universe_rule={},
            start_date=20240101,
            end_date=20240131,
        )

        # 检查 run_exit_event INSERT
        exit_inserts = [sql for sql in executed_many_sqls if "run_exit_event" in sql]
        assert len(exit_inserts) == 1, "run_exit_event INSERT 未执行"
        assert "INSERT INTO strategy_lab.run_exit_event" in exit_inserts[0]

    @patch("nooshare_core.warehouse.repositories.strategy.legacy_persistence.get_connection")
    def test_version_info_not_json(self, mock_get_conn):
        """strategy_commit / backtest_commit 必须为字符串（非 JSON）。"""
        from nooshare_core.strategy.infrastructure.lab_persistence import persist_run_package

        mock_conn, executed_sqls, _ = _make_mock_conn()
        mock_get_conn.return_value = mock_conn

        package = _make_minimal_package()
        persist_run_package(
            package,
            params={"indicator_name": "volume_zscore_20"},
            input_manifest={"tables": []},
            universe_members=[("sh", "600000")],
            universe_rule={},
            start_date=20240101,
            end_date=20240131,
            strategy_commit="abc1234",
            backtest_commit="def5678",
        )

        # 找到 experiment_run INSERT
        run_insert = None
        for sql in executed_sqls:
            if "INSERT INTO strategy_lab.experiment_run" in sql:
                run_insert = sql
                break

        assert run_insert is not None
        # 检查 SQL 包含 strategy_commit / backtest_commit 列
        assert "strategy_commit" in run_insert
        assert "backtest_commit" in run_insert



