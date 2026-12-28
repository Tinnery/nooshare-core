"""WP9 结果产物、校验与确定性重放测试。"""
from __future__ import annotations

import pytest

from nooshare_core.backtest.api.artifact import (
    ValidationError,
    assert_valid,
    compare_runs,
    deserialize,
    fingerprint_of,
    output_hash,
    roundtrip_hash,
    serialize,
    validate_result,
)
from nooshare_core.backtest.market_data.clock import shanghai_dt
from nooshare_core.backtest.execution.engine import EngineConfig, run
from nooshare_core.backtest.domain.models import Bar, TargetPortfolio


def _bar(date, symbol, o, h, l, c, pre=None, vol=10000.0):
    return Bar(date=date, symbol=symbol, open=o, high=h, low=l, close=c,
               volume=vol, mark_price=c, pre_close=pre if pre is not None else o,
               exchange="sh")


def _fixture():
    bars = {
        20240102: {
            "600519": _bar(20240102, "600519", 10.0, 10.2, 9.9, 10.1),
            "000001": _bar(20240102, "000001", 8.0, 8.1, 7.8, 7.9),
        },
        20240103: {
            "600519": _bar(20240103, "600519", 10.1, 10.5, 10.05, 10.4),
            "000001": _bar(20240103, "000001", 7.9, 7.95, 7.6, 7.65),
        },
        20240104: {
            "600519": _bar(20240104, "600519", 10.4, 10.8, 10.35, 10.7),
            "000001": _bar(20240104, "000001", 7.65, 7.8, 7.5, 7.55),
        },
    }
    targets = {
        20240102: TargetPortfolio(decision_date=20240102,
                                  weights={"600519": 0.5, "000001": 0.3}),
        20240103: TargetPortfolio(decision_date=20240103, weights={"600519": 0.6}),
    }
    return bars, targets


def _cfg():
    return EngineConfig(initial_cash=1_000_000.0, run_id="replay-run")


class TestValidation:
    def test_clean_result_passes_all_checks(self):
        bars, targets = _fixture()
        result = run(bars, targets, _cfg())
        report = validate_result(result, initial_cash=1_000_000.0)
        assert report.passed, [c.detail for c in report.failures]
        names = {c.name for c in report.checks}
        assert "fill_order_reference" in names
        assert "cash_conservation" in names
        assert "equity_identity" in names
        assert "ledger_has_fill_source" in names

    def test_all_ten_checks_present(self):
        bars, targets = _fixture()
        result = run(bars, targets, _cfg())
        report = validate_result(result, initial_cash=1_000_000.0)
        assert len(report.checks) == 13

    def test_detects_dangling_fill_reference(self):
        from dataclasses import replace
        bars, targets = _fixture()
        result = run(bars, targets, _cfg())
        # 篡改：把一条 Fill 的 order_id 改成不存在的值
        assert result.fills
        forged = replace(result.fills[0], order_id="nonexistent-order")
        result.fills = [forged] + list(result.fills[1:])
        report = validate_result(result, initial_cash=1_000_000.0)
        assert not report.passed
        assert any(c.name == "fill_order_reference" for c in report.failures)

    def test_detects_cash_conservation_break(self):
        bars, targets = _fixture()
        result = run(bars, targets, _cfg())
        # 篡改账本：插入一笔无来源现金
        from nooshare_core.backtest.domain.models import LedgerEntry
        result.ledger.append(LedgerEntry(date=20240104, kind="BUY",
                                         symbol="600519", shares=100,
                                         cash_delta=-999999.0))
        report = validate_result(result, initial_cash=1_000_000.0)
        assert not report.passed
        failed = {c.name for c in report.failures}
        assert "cash_conservation" in failed
        assert "ledger_has_fill_source" in failed

    def test_detects_negative_position(self):
        from dataclasses import replace
        bars, targets = _fixture()
        result = run(bars, targets, _cfg())
        assert result.positions
        result.positions[0] = replace(result.positions[0], shares=-100)
        report = validate_result(result, initial_cash=1_000_000.0)
        assert not report.passed
        assert any(c.name == "no_negative_position" for c in report.failures)

    def test_detects_equity_identity_break(self):
        from dataclasses import replace
        bars, targets = _fixture()
        result = run(bars, targets, _cfg())
        result.equity_curve[0] = replace(result.equity_curve[0], total_asset=1.0)
        report = validate_result(result, initial_cash=1_000_000.0)
        assert not report.passed
        assert any(c.name == "equity_identity" for c in report.failures)

    def test_detects_duplicate_fill_id(self):
        bars, targets = _fixture()
        result = run(bars, targets, _cfg())
        assert result.fills
        result.fills = list(result.fills) + [result.fills[0]]
        report = validate_result(result, initial_cash=1_000_000.0)
        assert not report.passed
        assert any(c.name == "fill_id_unique" for c in report.failures)

    def test_assert_valid_raises_with_details(self):
        from dataclasses import replace
        bars, targets = _fixture()
        result = run(bars, targets, _cfg())
        result.equity_curve[0] = replace(result.equity_curve[0], total_asset=0.0)
        with pytest.raises(ValidationError, match="结果校验失败"):
            assert_valid(result, initial_cash=1_000_000.0)

    def test_report_serializes(self):
        bars, targets = _fixture()
        result = run(bars, targets, _cfg())
        d = validate_result(result, initial_cash=1_000_000.0).to_dict()
        assert d["passed"] is True
        assert len(d["checks"]) == 13
        assert all("evidence" in c for c in d["checks"])


class TestDeterminism:
    def test_same_input_same_output_hash(self):
        bars, targets = _fixture()
        a = run(bars, targets, _cfg())
        b = run(bars, targets, _cfg())
        assert output_hash(a) == output_hash(b)

    def test_hash_ignores_dict_order(self):
        bars, targets = _fixture()
        reordered = {
            d: dict(reversed(list(day.items())))
            for d, day in reversed(list(bars.items()))
        }
        a = run(bars, targets, _cfg())
        b = run(reordered, targets, _cfg())
        assert output_hash(a) == output_hash(b)

    def test_different_input_different_hash(self):
        bars, targets = _fixture()
        a = run(bars, targets, _cfg())
        _, targets2 = _fixture()
        targets2[20240102] = TargetPortfolio(
            decision_date=20240102, weights={"600519": 0.9}
        )
        b = run(bars, targets2, _cfg())
        assert output_hash(a) != output_hash(b)

    def test_hash_excludes_wall_clock(self):
        """哈希不得包含运行时刻——否则每次执行都不同，确定性失去意义。"""
        bars, targets = _fixture()
        a = run(bars, targets, _cfg())
        b = run(bars, targets, _cfg())
        # 两次运行的 hash 相同即证明未纳入时间戳
        assert output_hash(a) == output_hash(b)


class TestFingerprint:
    def test_input_hash_stable(self):
        bars, targets = _fixture()
        result = run(bars, targets, _cfg())
        f1 = fingerprint_of(result, market_manifest={"source_id": "x"})
        f2 = fingerprint_of(result, market_manifest={"source_id": "x"})
        assert f1.input_hash == f2.input_hash

    def test_different_manifest_different_fingerprint(self):
        bars, targets = _fixture()
        result = run(bars, targets, _cfg())
        a = fingerprint_of(result, market_manifest={"source_id": "x"})
        b = fingerprint_of(result, market_manifest={"source_id": "y"})
        assert a.input_hash != b.input_hash

    def test_fingerprint_dict_contains_identity(self):
        bars, targets = _fixture()
        result = run(bars, targets, _cfg())
        d = fingerprint_of(result).to_dict()
        assert d["run_id"] == "replay-run"
        assert d["initial_cash"] == 1_000_000.0
        assert d["schema_version"] >= 2


class TestCompareRuns:
    def test_identical_runs(self):
        bars, targets = _fixture()
        a = run(bars, targets, _cfg())
        b = run(bars, targets, _cfg())
        report = compare_runs(a, b,
                              first_fingerprint=fingerprint_of(a),
                              second_fingerprint=fingerprint_of(b))
        assert report.identical
        assert report.detail == ""

    def test_same_input_different_output_is_flagged(self):
        """输入指纹相同、输出不同 → 必须标为缺陷。"""
        from dataclasses import replace
        bars, targets = _fixture()
        a = run(bars, targets, _cfg())
        b = run(bars, targets, _cfg())
        b.equity_curve[0] = replace(b.equity_curve[0], cash=0.0)
        report = compare_runs(a, b,
                              first_fingerprint=fingerprint_of(a),
                              second_fingerprint=fingerprint_of(b))
        assert not report.identical
        assert "非确定性缺陷" in report.detail

    def test_different_input_different_output_is_expected(self):
        bars, targets = _fixture()
        a = run(bars, targets, _cfg())
        _, targets2 = _fixture()
        targets2[20240102] = TargetPortfolio(
            decision_date=20240102, weights={"600519": 0.9}
        )
        b = run(bars, targets2, _cfg())
        report = compare_runs(
            a, b,
            first_fingerprint=fingerprint_of(a, market_manifest={"s": "1"}),
            second_fingerprint=fingerprint_of(b, market_manifest={"s": "2"}),
        )
        assert not report.identical
        assert "属预期" in report.detail


class TestSerializationRoundtrip:
    def test_roundtrip_preserves_output_hash(self):
        bars, targets = _fixture()
        result = run(bars, targets, _cfg())
        before, after = roundtrip_hash(result)
        assert before == after

    def test_roundtrip_json_is_parseable(self):
        import json
        bars, targets = _fixture()
        result = run(bars, targets, _cfg())
        text = serialize(result)
        payload = json.loads(text)
        assert payload["schema_version"] >= 2

    def test_roundtrip_keeps_references(self):
        bars, targets = _fixture()
        result = run(bars, targets, _cfg())
        back = deserialize(serialize(result))
        assert [o.order_id for o in back.orders] == [o.order_id for o in result.orders]
        assert [f.fill_id for f in back.fills] == [f.fill_id for f in result.fills]
        assert [t.trade_id for t in back.trades] == [t.trade_id for t in result.trades]

    def test_roundtrip_result_still_validates(self):
        bars, targets = _fixture()
        result = run(bars, targets, _cfg())
        back = deserialize(serialize(result))
        assert validate_result(back, initial_cash=1_000_000.0).passed


class TestReplayAcrossManyDays:
    def test_ten_day_run_is_deterministic(self):
        """多日场景的确定性：不因日期数量变化而漂移。"""
        bars = {}
        targets = {}
        price = 10.0
        for i in range(10):
            d = 20240102 + i
            bars[d] = {
                "600519": _bar(d, "600519", price, price + 0.2, price - 0.1, price + 0.1),
            }
            targets[d] = TargetPortfolio(decision_date=d, weights={"600519": 0.5})
            price += 0.1
        cfg = EngineConfig(initial_cash=100_000.0, run_id="ten-day")
        a = run(bars, targets, cfg)
        b = run(bars, targets, cfg)
        assert output_hash(a) == output_hash(b)
        assert validate_result(a, initial_cash=100_000.0).passed