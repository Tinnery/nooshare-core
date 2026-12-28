"""WP9 结果产物、确定性重放与自校验。

## 三层可复现性

1. **同一输入重复执行**：结果必须逐字节相同（``output_hash``）。
2. **序列化往返**：``to_dict`` → JSON → ``result_from_dict`` 后仍能校验通过，
   且关键引用关系不丢。
3. **引用完整性**：每个 Fill 必须指向存在的 Order；Trade 必须能由 Fill 重建；
   账本不得出现无来源的现金变化。

## 为什么 output_hash 不能包含时间戳

哈希一旦纳入运行时刻，同样的输入每次都会得出不同哈希，"确定性"就失去意义。
因此 ``run_fingerprint`` 只包含**输入身份**（引擎版本、schema 版本、数据与决策
manifest、配置），``output_hash`` 只包含**输出事实**（订单、成交、账本、权益）。
两者都不含墙钟时间。

## 验证不能只比指标

只比最终净值会漏掉大量缺陷：两条路径可能净值相同但订单完全不同。
``ValidationReport`` 逐项检查引用与守恒，并把每项结论连同证据一起输出。
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from nooshare_core.backtest.accounting.money import D
from nooshare_core.backtest.domain.models import SCHEMA_VERSION, BacktestResult


class ValidationError(ValueError):
    """校验发现不可接受的缺陷。"""


def _canonical_json(payload: Any) -> str:
    """稳定 JSON：键排序、无多余空白，保证同内容同字节。"""
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def hash_of(payload: Any) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class RunFingerprint:
    """一次运行的输入身份。不含墙钟时间——否则确定性无从谈起。"""

    engine_version: str
    schema_version: int
    run_id: str
    initial_cash: float
    config: Mapping[str, Any]
    market_manifest: Mapping[str, Any] | None = None
    decision_manifest: Mapping[str, Any] | None = None
    execution_model_id: str = "daily-bar"
    execution_model_version: str = "1"
    rulebook_version: str = "derived-v1"
    cost_model: str = "default"

    def to_dict(self) -> dict[str, Any]:
        return {
            "engine_version": self.engine_version,
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "initial_cash": self.initial_cash,
            "config": dict(self.config),
            "market_manifest": self.market_manifest,
            "decision_manifest": self.decision_manifest,
            "execution_model_id": self.execution_model_id,
            "execution_model_version": self.execution_model_version,
            "rulebook_version": self.rulebook_version,
            "cost_model": self.cost_model,
        }

    @property
    def input_hash(self) -> str:
        return hash_of(self.to_dict())


def fingerprint_of(
    result: BacktestResult,
    *,
    market_manifest: Mapping[str, Any] | None = None,
    decision_manifest: Mapping[str, Any] | None = None,
    execution_model_id: str = "daily-bar",
    execution_model_version: str = "1",
    rulebook_version: str = "derived-v1",
    cost_model: str = "default",
) -> RunFingerprint:
    return RunFingerprint(
        engine_version=result.metadata.engine_version,
        schema_version=result.schema_version or SCHEMA_VERSION,
        run_id=result.metadata.run_id,
        initial_cash=float(result.metadata.config.get("initial_cash", 0.0)),
        config=result.metadata.config,
        market_manifest=market_manifest,
        decision_manifest=decision_manifest,
        execution_model_id=execution_model_id,
        execution_model_version=execution_model_version,
        rulebook_version=rulebook_version,
        cost_model=cost_model,
    )


def output_payload(result: BacktestResult) -> dict[str, Any]:
    """参与输出哈希的事实集合。刻意排除 metadata 中的可变描述字段。"""
    return {
        "orders": [
            {
                "date": o.date, "symbol": o.symbol, "side": o.side,
                "requested_shares": o.requested_shares, "status": o.status,
                "reason": o.reason, "filled_shares": o.filled_shares,
                "order_id": o.order_id, "signal_id": o.signal_id,
                "decision_date": o.decision_date, "exit_event_id": o.exit_event_id,
                "trade_id": o.trade_id,
                "trigger_type": o.trigger_type, "trigger_price": o.trigger_price,
                "timestamp": str(o.timestamp) if o.timestamp else None,
            }
            for o in result.orders
        ],
        "fills": [
            {
                "date": f.date, "symbol": f.symbol, "side": f.side,
                "shares": f.shares, "price": f.price, "commission": f.commission,
                "stamp_duty": f.stamp_duty, "transfer_fee": f.transfer_fee,
                "slippage": f.slippage, "fill_id": f.fill_id, "order_id": f.order_id,
                "trade_id": f.trade_id, "exit_event_id": f.exit_event_id,
                "timestamp": str(f.timestamp) if f.timestamp else None,
            }
            for f in result.fills
        ],
        "ledger": [
            {
                "date": e.date, "kind": e.kind, "symbol": e.symbol,
                "shares": e.shares, "cash_delta": e.cash_delta, "note": e.note,
                "timestamp": str(e.timestamp) if e.timestamp else None,
            }
            for e in result.ledger
        ],
        "equity_curve": [
            {
                "date": p.date, "cash": p.cash, "market_value": p.market_value,
                "total_asset": p.total_asset, "nav": p.nav,
                "cumulative_return": p.cumulative_return,
            }
            for p in result.equity_curve
        ],
        "positions": [
            {
                "date": p.date, "symbol": p.symbol, "shares": p.shares,
                "avg_cost": p.avg_cost, "last_price": p.last_price,
                "market_value": p.market_value, "price_stale": p.price_stale,
            }
            for p in result.positions
        ],
        "trades": [
            {
                "trade_id": t.trade_id, "symbol": t.symbol, "status": t.status,
                "opened_date": t.opened_date, "closed_date": t.closed_date,
                "entry_qty": t.entry_qty, "exit_qty": t.exit_qty,
                "open_qty": t.open_qty, "net_pnl": t.net_pnl,
                "total_cost": t.total_cost, "exit_reason": t.exit_reason,
            }
            for t in result.trades
        ],
        "trade_fill_allocations": [
            {
                "trade_id": a.trade_id, "fill_id": a.fill_id,
                "allocation_role": a.allocation_role, "allocated_qty": a.allocated_qty,
            }
            for a in result.trade_fill_allocations
        ],
        "deviations": [
            {
                "date": d.date, "symbol": d.symbol, "target_weight": d.target_weight,
                "target_shares": d.target_shares, "filled_shares": d.filled_shares,
                "reason": d.reason,
            }
            for d in result.deviations
        ],
        "costs": {
            "commission": result.costs.commission,
            "stamp_duty": result.costs.stamp_duty,
            "transfer_fee": result.costs.transfer_fee,
            "slippage": result.costs.slippage,
        },
        "exit_events": [
            {
                "exit_event_id": e.exit_event_id, "trade_id": e.trade_id,
                "decision_date": e.decision_date, "reason": e.reason,
                "reference_price": e.reference_price, "stop_price": e.stop_price,
                "take_price": e.take_price, "status": e.status,
                "trigger_type": e.trigger_type,
                "timestamp": str(e.timestamp) if e.timestamp else None,
            }
            for e in result.exit_events
        ],
        "metrics": dict(result.metrics),
        "disclosure": dict(result.disclosure),
    }


def output_hash(result: BacktestResult) -> str:
    """输出事实的确定性哈希。同一输入重复执行必须得到同一值。"""
    return hash_of(output_payload(result))


# --------------------------------------------------------------------------
# 引用与守恒校验
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ValidationCheck:
    """单项校验结论。证据随结论一起输出，便于复核而非只给"通过"。"""

    name: str
    passed: bool
    detail: str = ""
    evidence: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ValidationReport:
    checks: tuple[ValidationCheck, ...] = ()

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks)

    @property
    def failures(self) -> tuple[ValidationCheck, ...]:
        return tuple(c for c in self.checks if not c.passed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "checks": [
                {"name": c.name, "passed": c.passed, "detail": c.detail,
                 "evidence": dict(c.evidence)}
                for c in self.checks
            ],
        }


def validate_result(result: BacktestResult, *, initial_cash: float | None = None) -> ValidationReport:
    """校验引用完整性与会计守恒。

    每项失败都带证据，不做"看起来没问题"式的通过。
    """
    checks: list[ValidationCheck] = []

    order_ids = {o.order_id for o in result.orders if o.order_id}
    fill_ids = {f.fill_id for f in result.fills if f.fill_id}
    trade_ids = {t.trade_id for t in result.trades if t.trade_id}

    # 1) Fill 必须指向存在的 Order
    orphan_fills = [f.fill_id for f in result.fills if f.order_id not in order_ids]
    checks.append(ValidationCheck(
        name="fill_order_reference",
        passed=not orphan_fills,
        detail="" if not orphan_fills else f"{len(orphan_fills)} 条 Fill 指向不存在的 Order",
        evidence={"orphan_fill_ids": orphan_fills[:10]},
    ))

    # 2) Fill 唯一身份
    dup_fills = len(result.fills) - len(fill_ids)
    checks.append(ValidationCheck(
        name="fill_id_unique",
        passed=dup_fills == 0,
        detail="" if dup_fills == 0 else f"{dup_fills} 条 Fill 身份重复",
    ))

    # 3) 每个成交数量必须为正
    bad_qty = [f.fill_id for f in result.fills if f.shares <= 0]
    checks.append(ValidationCheck(
        name="fill_positive_quantity",
        passed=not bad_qty,
        detail="" if not bad_qty else f"{len(bad_qty)} 条 Fill 数量非正",
        evidence={"fill_ids": bad_qty[:10]},
    ))

    # 4) Order 的已成交数量必须等于关联 Fill 之和
    filled_by_order: dict[str, int] = {}
    for f in result.fills:
        filled_by_order[f.order_id] = filled_by_order.get(f.order_id, 0) + f.shares
    mismatch = [
        (o.order_id, o.filled_shares, filled_by_order.get(o.order_id, 0))
        for o in result.orders
        if filled_by_order.get(o.order_id, 0) != o.filled_shares
    ]
    checks.append(ValidationCheck(
        name="order_filled_matches_fills",
        passed=not mismatch,
        detail="" if not mismatch else f"{len(mismatch)} 个 Order 的成交数量与 Fill 之和不符",
        evidence={"mismatches": mismatch[:5]},
    ))

    # 5) Trade-Fill 分配必须引用存在的 Trade 与 Fill
    bad_alloc = [
        a for a in result.trade_fill_allocations
        if a.trade_id not in trade_ids or a.fill_id not in fill_ids
    ]
    checks.append(ValidationCheck(
        name="allocation_references",
        passed=not bad_alloc,
        detail="" if not bad_alloc else f"{len(bad_alloc)} 条分配引用悬空",
        evidence={"allocations": [
            {"trade_id": a.trade_id, "fill_id": a.fill_id} for a in bad_alloc[:5]
        ]},
    ))

    # 6) 分配数量不得超过对应 Fill 的实际数量
    fill_qty = {f.fill_id: f.shares for f in result.fills}
    per_fill_alloc: dict[str, int] = {}
    for a in result.trade_fill_allocations:
        per_fill_alloc[a.fill_id] = per_fill_alloc.get(a.fill_id, 0) + a.allocated_qty
    over = [
        (fid, qty, fill_qty.get(fid)) for fid, qty in per_fill_alloc.items()
        if fill_qty.get(fid) is not None and qty > fill_qty[fid]
    ]
    checks.append(ValidationCheck(
        name="allocation_within_fill",
        passed=not over,
        detail="" if not over else f"{len(over)} 个 Fill 的分配总量超过成交数量",
        evidence={"over_allocated": over[:5]},
    ))

    # 7) 现金守恒：期末现金 = 初始现金 + 全部账本现金变动
    cash_from_ledger = sum(
        (D(e.cash_delta) for e in result.ledger if e.kind != "MARK"),
        Decimal("0"),
    )
    init = (
        D(initial_cash)
        if initial_cash is not None
        else D(result.metadata.config.get("initial_cash", 0.0))
    )
    final_cash = D(result.equity_curve[-1].cash) if result.equity_curve else init
    expected = init + cash_from_ledger
    delta = abs(expected - final_cash)
    checks.append(ValidationCheck(
        name="cash_conservation",
        passed=delta < Decimal("0.000001"),
        detail="" if delta < Decimal("0.000001") else
        f"期末现金 {final_cash} != 初始 {init} + 账本 {cash_from_ledger}（差 {delta}）",
        evidence={"initial": init, "ledger_sum": cash_from_ledger,
                  "final_cash": final_cash, "delta": delta},
    ))

    # 8) 不存在超卖：任何时点持仓不得为负
    negative = [(p.date, p.symbol, p.shares) for p in result.positions if p.shares < 0]
    checks.append(ValidationCheck(
        name="no_negative_position",
        passed=not negative,
        detail="" if not negative else f"{len(negative)} 条持仓快照为负",
        evidence={"negative": negative[:5]},
    ))

    # 9) 权益 = 现金 + 市值
    bad_equity = [
        (p.date, D(p.total_asset), D(p.cash) + D(p.market_value))
        for p in result.equity_curve
        if abs(D(p.total_asset) - (D(p.cash) + D(p.market_value))) > Decimal("0.0001")
    ]
    checks.append(ValidationCheck(
        name="equity_identity",
        passed=not bad_equity,
        detail="" if not bad_equity else f"{len(bad_equity)} 个权益点不满足 现金+市值",
        evidence={"mismatches": bad_equity[:5]},
    ))

    # 10) 账本不得出现无来源的现金变化：每笔 BUY/SELL 必须能对应到 Fill
    ledger_cash = [
        e for e in result.ledger if e.kind in ("BUY", "SELL")
    ]
    unexplained = []
    # 按 (date, symbol, shares) 多重集比对
    from collections import Counter
    fill_keys = Counter((f.date, f.symbol, f.shares) for f in result.fills)
    for e in ledger_cash:
        key = (e.date, e.symbol, e.shares)
        if fill_keys[key] <= 0:
            unexplained.append({"date": e.date, "symbol": e.symbol, "shares": e.shares})
        else:
            fill_keys[key] -= 1
    checks.append(ValidationCheck(
        name="ledger_has_fill_source",
        passed=not unexplained,
        detail="" if not unexplained else f"{len(unexplained)} 条账本现金变动无对应成交",
        evidence={"unexplained": unexplained[:5]},
    ))

    # 11) ExitEvent 必须指向存在的 Trade
    orphan_exits = [e.exit_event_id for e in result.exit_events if e.trade_id not in trade_ids]
    checks.append(ValidationCheck(
        name="exit_event_trade_reference",
        passed=not orphan_exits,
        detail="" if not orphan_exits else f"{len(orphan_exits)} 个 ExitEvent 指向不存在的 Trade",
        evidence={"orphan_exitits": orphan_exits[:10]},
    ))

    # 12) ExitEvent 状态必须是 pending/partial/complete/abandoned
    valid_statuses = {"pending", "partial", "complete", "abandoned"}
    bad_status = [e.exit_event_id for e in result.exit_events if e.status not in valid_statuses]
    checks.append(ValidationCheck(
        name="exit_event_status_valid",
        passed=not bad_status,
        detail="" if not bad_status else f"{len(bad_status)} 个 ExitEvent 状态非法",
        evidence={"bad_statuses": bad_status[:10]},
    ))

    # 13) ExitEvent 的 trigger_type 必须是 gap 或 touch
    valid_triggers = {"gap", "touch"}
    bad_trigger = [e.exit_event_id for e in result.exit_events if e.trigger_type not in valid_triggers]
    checks.append(ValidationCheck(
        name="exit_event_trigger_valid",
        passed=not bad_trigger,
        detail="" if not bad_trigger else f"{len(bad_trigger)} 个 ExitEvent trigger_type 非法",
        evidence={"bad_triggers": bad_trigger[:10]},
    ))

    return ValidationReport(checks=tuple(checks))


def assert_valid(result: BacktestResult, *, initial_cash: float | None = None) -> None:
    """校验失败即抛错，用于 CI 与运行后自检。"""
    report = validate_result(result, initial_cash=initial_cash)
    if not report.passed:
        raise ValidationError(
            "结果校验失败：\n"
            + "\n".join(f"  - {c.name}: {c.detail}" for c in report.failures)
        )


# --------------------------------------------------------------------------
# 重放
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ReplayReport:
    """重放对比结论。"""

    first_hash: str
    second_hash: str
    identical: bool
    first_fingerprint: str
    second_fingerprint: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "first_hash": self.first_hash,
            "second_hash": self.second_hash,
            "identical": self.identical,
            "first_fingerprint": self.first_fingerprint,
            "second_fingerprint": self.second_fingerprint,
            "detail": self.detail,
        }


def compare_runs(
    first: BacktestResult,
    second: BacktestResult,
    *,
    first_fingerprint: RunFingerprint | None = None,
    second_fingerprint: RunFingerprint | None = None,
) -> ReplayReport:
    """比较两次运行是否完全一致。

    输入指纹不同则结果不同是**合理**的，但必须明确区分：
    「输入相同、输出不同」才是缺陷；「输入不同、输出不同」是预期。
    """
    h1, h2 = output_hash(first), output_hash(second)
    f1 = first_fingerprint.input_hash if first_fingerprint else ""
    f2 = second_fingerprint.input_hash if second_fingerprint else ""
    same_input = f1 == f2 if (f1 and f2) else True
    identical = h1 == h2

    detail = ""
    if same_input and not identical:
        detail = "输入指纹相同但输出哈希不同：存在非确定性缺陷"
    elif not same_input:
        detail = "输入指纹不同：输出不同属预期，不作为一致性证据"

    return ReplayReport(
        first_hash=h1, second_hash=h2, identical=identical,
        first_fingerprint=f1, second_fingerprint=f2, detail=detail,
    )


def serialize(result: BacktestResult) -> str:
    """序列化为稳定 JSON 文本（缩进便于人工复核）。"""
    return json.dumps(
        result.to_dict(), sort_keys=True, ensure_ascii=False, indent=2, default=str
    )


def deserialize(text: str) -> BacktestResult:
    from nooshare_core.backtest.domain.models import result_from_dict

    return result_from_dict(json.loads(text))


def roundtrip_hash(result: BacktestResult) -> tuple[str, str]:
    """序列化往返，返回 (原哈希, 往返后哈希)。二者必须相同。"""
    before = output_hash(result)
    after = output_hash(deserialize(serialize(result)))
    return before, after


__all__ = [
    "ReplayReport",
    "RunFingerprint",
    "ValidationCheck",
    "ValidationError",
    "ValidationReport",
    "assert_valid",
    "compare_runs",
    "deserialize",
    "fingerprint_of",
    "hash_of",
    "output_hash",
    "output_payload",
    "roundtrip_hash",
    "serialize",
    "validate_result",
]
