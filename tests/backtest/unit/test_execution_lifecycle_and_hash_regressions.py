"""执行生命周期与输入哈希回归测试。

每一项对应一条具体的原问题，测试断言"问题不再发生"而非仅测happy path：
- 决策在无 Bar 时间点到达时，ExitEvent 仍被完整登记（原根因）
- 空目标组合与无新目标区分（清仓语义）
- 迟到决策不能使用已开始的 Bar Open
- P2-5: minute JSONL 走 TimeBar 路径；tick 显式拒绝
- P2-6: DailyBarSourceAdapter round-trip 保留执行元数据
- P2-9: content_hash 覆盖影响执行结果的字段，且对非日线 payload 不崩溃
"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from nooshare_core.backtest.market_data.clock import shanghai_dt
from nooshare_core.backtest.market_data.marketdata import (
    Completeness,
    Resolution,
    TimeBarPayload,
    envelope_for_time_bar,
)
from nooshare_core.backtest.domain.models import Bar, TargetPortfolio, event_id


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

def _timebar(date, h0, m0, h1, m1, *, symbol="600519", o=10.0, c=10.1):
    payload = TimeBarPayload(
        interval_start=shanghai_dt(date, h0, m0),
        interval_end=shanghai_dt(date, h1, m1),
        open=o, high=max(o, c) + 0.2, low=min(o, c) - 0.1, close=c,
        volume=10000.0, completeness=Completeness.COMPLETE,
    )
    return envelope_for_time_bar(
        event_id=f"tb:{date}:{symbol}:{h0}{m0:02d}-{h1}{m1:02d}",
        symbol_id=symbol, exchange="sh", payload=payload,
        source_id="regression", source_version="v1",
        available_at=shanghai_dt(date, h1, m1),
    )


class TestUnifiedDecisionIntake:
    """决策生命周期：有/无 Bar 时间点统一收取。"""

    def test_exit_signal_at_no_bar_time_still_creates_exit_event(self):
        """原根因：决策 available_at 落在无 Bar 时间点时，
        旧代码只保存 weights 并 continue，跳过 ExitEvent 创建。"""
        from nooshare_core.backtest.execution.intraday import IntradayDecision, run_timebar_backtest

        # Bar 的 interval_end 在 09:31 / 09:32；决策在 09:31:30（无 Bar 时刻）到达。
        events = [
            _timebar(20240102, 9, 30, 9, 31),
            _timebar(20240102, 9, 31, 9, 32),
            _timebar(20240103, 9, 30, 9, 31),
            _timebar(20240103, 9, 31, 9, 32),
        ]
        buy = IntradayDecision(
            decision_id="buy", available_at=shanghai_dt(20240102, 9, 31),
            weights={"600519": 0.5}, decision_date=20240102,
        )
        # 09:31:30 无对应 Bar 结束时刻
        from datetime import datetime
        late = shanghai_dt(20240103, 9, 31).replace(second=30)
        exit_dec = IntradayDecision(
            decision_id="exit", available_at=late,
            weights={"600519": 0.0}, decision_date=20240103,
            exit_signals={"600519": ("MANUAL", 10.0, 0.0, 0.0, "gap")},
        )
        result = run_timebar_backtest(
            events, [buy, exit_dec], initial_cash=100_000,
            pre_closes={(20240102, "600519"): 10.0, (20240103, "600519"): 10.1},
        )
        assert len(result.exit_events) >= 1, "无 Bar 时间点的决策必须创建 ExitEvent"
        assert result.exit_events[0].reason == "MANUAL"

    def test_empty_target_distinguished_from_no_new_target(self):
        """空 weights 的目标组合必须触发清仓（有持仓时）。"""
        from nooshare_core.backtest.execution.intraday import IntradayDecision, run_timebar_backtest

        events = [
            _timebar(20240102, 9, 30, 9, 31),
            _timebar(20240102, 9, 31, 9, 32),
            _timebar(20240103, 9, 30, 9, 31),
            _timebar(20240103, 9, 31, 9, 32),
        ]
        dec = [
            IntradayDecision("buy", shanghai_dt(20240102, 9, 31), {"600519": 0.5}, 20240102),
            IntradayDecision("clear", shanghai_dt(20240103, 9, 31), {}, 20240103),
        ]
        result = run_timebar_backtest(
            events, dec, initial_cash=100_000,
            pre_closes={(20240102, "600519"): 10.0, (20240103, "600519"): 10.1},
        )
        sells = [f for f in result.fills if f.symbol == "600519" and f.side == "SELL"]
        assert sells, "空目标组合必须产生清仓 SELL，不能当成无决策跳过"

    def test_late_decision_cannot_use_started_bar_open(self):
        """决策 09:31:30 到达，不能用 09:31 开始的 Bar 的 Open 成交。"""
        from nooshare_core.backtest.execution.intraday import IntradayDecision, run_timebar_backtest

        events = [
            _timebar(20240102, 9, 30, 9, 31),
            _timebar(20240102, 9, 31, 9, 32, o=99.0, c=99.0),
        ]
        late = shanghai_dt(20240102, 9, 31).replace(second=30)
        dec = [IntradayDecision("late", late, {"600519": 0.5}, 20240102)]
        result = run_timebar_backtest(
            events, dec, initial_cash=100_000,
            pre_closes={(20240102, "600519"): 10.0},
        )
        # 无一笔成交使用 99.0（迟到决策不能消费 09:31 区间 Open）
        assert all(abs(f.price - 99.0) > 0.01 for f in result.fills), \
            "迟到决策不得用已开始区间的 Open 成交"
        # 且留下了未执行偏差
        assert any(d.reason == "NO_MARKET_DATA_BEFORE_END" for d in result.deviations)


class TestP25ResolutionRouting:
    """CLI 按分辨率路由。"""

    def _write_minute_jsonl(self, tmp_path):
        events = tmp_path / "events.jsonl"
        recs = []
        for date in (20240102, 20240103):
            ds = str(date)
            iso = f"{ds[:4]}-{ds[4:6]}-{ds[6:]}"  # Python 3.10 fromisoformat 需扩展格式
            for h, m in [(9, 30), (9, 31), (9, 32)]:
                recs.append({
                    "event_id": f"bar:{date}:{h}{m}",
                    "event_type": "bar", "symbol_id": "600519", "exchange": "sh",
                    "trading_date": date,
                    "event_timestamp": f"{iso}T{h:02d}:{m+1:02d}:00+08:00",
                    "available_at": f"{iso}T{h:02d}:{m+1:02d}:00+08:00",
                    "timestamp_precision": "second", "resolution": "minute",
                    "payload": {
                        "interval_start": f"{iso}T{h:02d}:{m:02d}:00+08:00",
                        "interval_end": f"{iso}T{h:02d}:{m+1:02d}:00+08:00",
                        "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.1,
                        "volume": 10000.0,
                    },
                })
        events.write_text("\n".join(json.dumps(r) for r in recs) + "\n", encoding="utf-8")
        return events

    def test_minute_jsonl_uses_timebar_model(self, tmp_path):
        from nooshare_core.backtest.cli import main
        events = self._write_minute_jsonl(tmp_path)
        dec = tmp_path / "dec.json"
        dec.write_text(json.dumps({
            "20240102": {"weights": {"600519": 0.5}},
            "20240103": {"weights": {"600519": 0.5}},
        }), encoding="utf-8")
        out = tmp_path / "out"
        rc = main(["run", "--input", str(events), "--decisions", str(dec),
                   "--output-dir", str(out), "--run-id", "minute-route"])
        assert rc == 0
        fp = json.loads((out / "fingerprint.json").read_text(encoding="utf-8"))
        assert fp["disclosure"]["execution_model_id"] == "timebar-open-proxy"
        assert fp["disclosure"]["resolution"] == "minute"

    def test_tick_jsonl_explicitly_rejected(self, tmp_path, capsys):
        from nooshare_core.backtest.cli import main
        events = tmp_path / "tick.jsonl"
        events.write_text(json.dumps({
            "event_id": "t1", "event_type": "trade_tick", "symbol_id": "600519",
            "exchange": "sh", "trading_date": 20240102,
            "event_timestamp": "2024-01-02T09:30:00+08:00",
            "available_at": "2024-01-02T09:30:00+08:00",
            "timestamp_precision": "second", "resolution": "tick",
            "payload": {"price": 10.0, "volume": 100},
        }) + "\n", encoding="utf-8")
        dec = tmp_path / "dec.json"
        dec.write_text(json.dumps({"20240102": {"weights": {"600519": 0.5}}}), encoding="utf-8")
        rc = main(["run", "--input", str(events), "--decisions", str(dec),
                   "--output-dir", str(tmp_path / "out")])
        assert rc == 2
        assert "tick" in capsys.readouterr().err


class TestP26MetadataRoundTrip:
    """Bar 适配器的执行元数据双向可逆。"""

    def test_execution_fields_survive_round_trip(self):
        from nooshare_core.backtest.market_data.sources import DailyBarSourceAdapter

        bar = Bar(
            date=20240102, symbol="600519", open=10.0, high=10.2, low=9.9, close=10.1,
            volume=10000, pre_close=10.0, mark_price=10.1,
            is_st=True, is_suspended=False, no_limit=True,
            limit_up_price=11.0, limit_down_price=9.0,
            trading_days_since_list=100, list_date=20200101,
            exchange="sh",
        )
        adapter = DailyBarSourceAdapter(bars_by_date={20240102: {"600519": bar}})
        restored = adapter.to_bars_by_date()[20240102]["600519"]
        assert restored.is_st is True
        assert restored.no_limit is True
        assert restored.limit_up_price == 11.0
        assert restored.limit_down_price == 9.0
        assert float(restored.mark_price) == 10.1
        assert restored.trading_days_since_list == 100
        assert restored.list_date == 20200101


class TestP29ContentHash:
    """content_hash 覆盖影响执行结果的字段。"""

    def test_same_close_different_open_produces_different_hash(self, tmp_path):
        from nooshare_core.backtest.market_data.sources import JsonlMarketDataSource

        def payload(open_px):
            return {
                "event_id": "bar:1", "event_type": "bar", "symbol_id": "600519",
                "exchange": "sh", "trading_date": 20240102,
                "event_timestamp": "2024-01-02T15:00:00+08:00",
                "available_at": "2024-01-02T15:00:00+08:00",
                "timestamp_precision": "date", "resolution": "daily",
                "payload": {"open": open_px, "high": 10.5, "low": 9.5,
                            "close": 10.0, "volume": 10000, "pre_close": 10.0},
            }

        f1 = tmp_path / "a.jsonl"
        f1.write_text(json.dumps(payload(9.0)) + "\n", encoding="utf-8")
        f2 = tmp_path / "b.jsonl"
        f2.write_text(json.dumps(payload(10.0)) + "\n", encoding="utf-8")
        h1 = JsonlMarketDataSource(f1).get_manifest().content_hash
        h2 = JsonlMarketDataSource(f2).get_manifest().content_hash
        assert h1 != h2, "同 close 不同 open 必须产生不同 content_hash"

    def test_timebar_payload_does_not_crash_manifest(self, tmp_path):
        from nooshare_core.backtest.market_data.sources import JsonlMarketDataSource
        rec = {
            "event_id": "tb:1", "event_type": "bar", "symbol_id": "600519",
            "exchange": "sh", "trading_date": 20240102,
            "event_timestamp": "2024-01-02T09:31:00+08:00",
            "available_at": "2024-01-02T09:31:00+08:00",
            "timestamp_precision": "second", "resolution": "minute",
            "payload": {
                "interval_start": "2024-01-02T09:30:00+08:00",
                "interval_end": "2024-01-02T09:31:00+08:00",
                "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.1, "volume": 10000,
            },
        }
        f = tmp_path / "tb.jsonl"
        f.write_text(json.dumps(rec) + "\n", encoding="utf-8")
        m = JsonlMarketDataSource(f).get_manifest()
        assert m.content_hash is not None


class TestP11UnifiedEntry:
    """P1-1: engine.run 是唯一公共入口，按 Resolution 分发。"""

    def test_engine_run_dispatches_daily_and_timebar(self):
        from nooshare_core.backtest.execution.engine import run, EngineError
        from nooshare_core.backtest.execution.intraday import IntradayDecision
        from nooshare_core.backtest.domain.models import Bar

        # 日线路径：旧签名兼容
        bars = {20240102: {"600519": Bar(
            date=20240102, symbol="600519", open=10.0, high=10.2,
            low=9.9, close=10.1, pre_close=10.0,
        )}}
        tp = TargetPortfolio(decision_date=20240102, weights={"600519": 0.5})
        daily = run(bars, {20240102: tp})
        assert daily.metadata.engine_version

        # 区间路径：契约签名分发
        events = [_timebar(20240102, 9, 30, 9, 31), _timebar(20240102, 9, 31, 9, 32)]
        dec = [IntradayDecision("buy", shanghai_dt(20240102, 9, 31),
                                {"600519": 0.5}, 20240102)]
        tb = run(resolution="minute", events=events, decision_events=dec,
                 timebar_config={"initial_cash": 100_000,
                                 "pre_closes": {(20240102, "600519"): 10.0}})
        assert tb.metadata.config["execution_model_id"] == "timebar-open-proxy"

        # tick 显式拒绝
        with pytest.raises(EngineError):
            run(resolution="tick", events=[], decision_events=[])

    def test_cli_does_not_import_timebar_driver_directly(self):
        import inspect
        from pathlib import Path

        from nooshare_core.backtest import cli

        source = inspect.getsource(cli)
        tasks_dir = Path(inspect.getfile(cli)).parent / "tasks"
        source += "".join(
            path.read_text(encoding="utf-8") for path in sorted(tasks_dir.glob("*.py"))
        )
        # 编排链路（CLI → Task）只能通过 engine.run 统一入口，
        # 不得直接 import 专用 Driver；编排抽出后断言范围随之扩展。
        assert "from .intraday import run_timebar_backtest" not in source
        assert "from ..intraday import run_timebar_backtest" not in source
        assert "engine_run" in source

    def test_run_timebar_backtest_is_not_public_api(self):
        """P1-1: run_timebar_backtest 不得作为包级公开 API。

        只断言 not in __all__ 是不够的：__all__ 漏写一个名字，
        from nooshare_core.backtest import run_timebar_backtest 依然可用。
        因此同时断言它不在包命名空间中，并断言公开入口是 engine.run。

        该函数的**行为**（目标时间因果门禁）由
        test_p13_position_gating.py 逐场景守护，这里只负责导出面。
        """
        import nooshare_core.backtest
        assert "run_timebar_backtest" not in nooshare_core.backtest.__all__, (
            "run_timebar_backtest must not be re-exported; use engine.run()"
        )
        assert not hasattr(nooshare_core.backtest, "run_timebar_backtest"), (
            "run_timebar_backtest 仍可从包命名空间直接取到，等于仍是公开 API"
        )
        # 公开统一入口必须存在且可调用
        assert callable(nooshare_core.backtest.run)
