"""回测领域数据结构。

目标仓位、订单、成交、实际持仓、交易生命周期是不同对象，不可混用
（见 Design: backtest-implementation）。所有对象均为不可变数据类，
结果可序列化、可复核。

V0.2：加入稳定事件身份（Order/Fill/Trade）、TradeFillAllocation 与 Schema Version。
事件 ID 由 run_id + 确定性序号经 UUID5 生成：不依赖随机数/当前时间，
相同输入与 run_id 重复执行结果一致；不同 run 身份不冲突。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime
from decimal import Decimal
from functools import cache
from typing import Any, get_args, get_type_hints

from nooshare_core.backtest.accounting.money import D

# 固定命名空间：仅用于把回测事件映射为稳定 UUID，不对外暴露为密钥。
EVENT_NAMESPACE = uuid.UUID("6f8d1b3a-2c47-5e91-9a04-7b3d6e2f18c5")

SCHEMA_VERSION = 2
LEGACY_SCHEMA_VERSION = 0  # 无事件身份的旧 JSON，不伪造历史关联

# 退出原因常量
EXIT_STOP_LOSS = "STOP_LOSS"
EXIT_TAKE_PROFIT = "TAKE_PROFIT"
EXIT_STRATEGY = "STRATEGY_EXIT"

# 涨跌停规则来源（Bar.limit_rule_source 的受控词表）。
# 语义按 market.listing_price_limit 的数据契约（见 warehouse ORM 注释）：
# 有覆盖行 = 显式事实；limit_applies=false = 当日无涨跌幅限制；无覆盖行 = UNKNOWN。
LIMIT_SOURCE_PIT = "pit_table"        # 来自 PIT 表的显式事实
LIMIT_SOURCE_DERIVED = "derived"      # 板块前缀推导，仅在一次 Run 明确授权时允许
LIMIT_SOURCE_MISSING = "missing"      # 无 PIT 覆盖行且未授权推导 -> UNKNOWN，拒绝判定
LIMIT_SOURCE_CONFLICT = "conflict"    # 同一天有多条互相重叠的 PIT 区间 -> 数据缺陷
LIMIT_SOURCE_UNRESOLVED = ""          # 调用方未做规则解析（历史调用路径）
LIMIT_RULE_SOURCES = (
    LIMIT_SOURCE_PIT,
    LIMIT_SOURCE_DERIVED,
    LIMIT_SOURCE_MISSING,
    LIMIT_SOURCE_CONFLICT,
    LIMIT_SOURCE_UNRESOLVED,
)


def exit_event_id(
    run_id: str,
    trade_id: str,
    decision_date: int,
    reason: str,
    reference_price: float = 0.0,
    stop_price: float = 0.0,
    take_price: float = 0.0,
) -> str:
    """确定性生成 ExitEvent UUID（UUID5）。

    同一回测中同一 Trade、同一次退出触发，必须只有一个稳定的 ExitEvent ID。
    """
    key = ":".join([
        str(run_id), "exit", str(trade_id), str(decision_date),
        str(reason), str(reference_price), str(stop_price), str(take_price),
    ])
    return str(uuid.uuid5(EVENT_NAMESPACE, key))


def event_id(run_id: str, kind: str, *parts: Any) -> str:
    """确定性生成事件 UUID（UUID5，namespace + run_id + kind + 序号）。"""
    key = ":".join([str(run_id), kind, *[str(p) for p in parts]])
    return str(uuid.uuid5(EVENT_NAMESPACE, key))


@cache
def _decimal_field_names(cls) -> frozenset[str]:
    """Fields declared as Decimal (or Decimal | None) on a dataclass."""
    names: set[str] = set()
    for name, hint in get_type_hints(cls).items():
        if hint is Decimal or Decimal in get_args(hint):
            names.add(name)
    return frozenset(names)


def _json_ready(value: Any) -> Any:
    """Decimals are accounting values, not JSON numbers: serialize as strings.

    ``result_from_dict`` converts them back to Decimal, so a JSON round-trip
    preserves the accounting boundary instead of silently going through binary
    floating point.
    """
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _json_ready(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_ready(item) for item in value]
    return value


def _coerce(cls, data: dict[str, Any], renames: dict[str, str] | None = None):
    """从 dict 还原 dataclass，兼容旧字段名；忽略无法识别的键而不静默丢关键关联。

    P1-7: 自动将 ISO 格式时间戳字符串转换为 timezone-aware datetime 对象。
    """
    from datetime import datetime
    renames = renames or {}
    allowed = {f.name for f in fields(cls)}
    kwargs = {}
    for k, v in data.items():
        key = renames.get(k, k)
        if key in allowed:
            # P1-7: 检测 timestamp 字段并转换
            if key == "timestamp" and isinstance(v, str) and v:
                try:
                    dt = datetime.fromisoformat(v)
                    # 确保 timezone-aware
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=UTC)
                    kwargs[key] = dt
                except (ValueError, AttributeError):
                    kwargs[key] = v
            else:
                if key in _decimal_field_names(cls) and v is not None:
                    if isinstance(v, Decimal):
                        kwargs[key] = v
                    elif isinstance(v, str):
                        kwargs[key] = Decimal(v)
                    elif isinstance(v, (int, float)):
                        kwargs[key] = Decimal(str(v))
                    else:
                        kwargs[key] = v
                else:
                    kwargs[key] = v
    return cls(**kwargs)


# ---------- 输入：市场数据 ----------

@dataclass(frozen=True)
class Bar:
    """单只证券单个交易日的行情。

    V0.4 双口径（见 design implementation-docs/nooshare-backtest/execution-model.md）：
    - open/high/low/close：Raw 可交易价格（成交、股数换算、涨跌停、费用）；
    - mark_price：账户盯市估值价。V0.7（X5-B 实验裁决）必须传 Raw close：\n          账户经济账务按真实价格盯市；HFQ 归一化基准（面板首日）在买入日 F != F_panel_start 时\n          把买入前的公司行为因子差计入持仓（X5-B 实证虚假 +50%）；\n          绝对 HFQ 价内含上市以来全部复权因子，同样禁止；\n    - pre_close：Raw 前收盘价，涨跌停价计算基准（禁止用 HFQ 前收盘计算）；
    - limit_up_price/limit_down_price：执行日生效的涨跌停价（调用方或规则解析器按 PIT 规则计算）；
    - no_limit：无涨跌幅限制日（IPO 初期等），True 时跳过涨跌停判定；
    - trading_days_since_list：执行日是该股上市后第几个交易日（按交易日历计算），
      供 IPO 无涨跌幅限制期判定；
    - list_date：上市日（YYYYMMDD），未上市判定用；
    - is_limit_up/is_limit_down：收盘状态标记，仅参考信息，不参与开盘订单判定；
    - is_st：ST 状态（供策略股票池政策过滤）；
    - limit_rule_source：涨跌停规则来源（LIMIT_SOURCE_*）。pit_table=市场 PIT 事实，
      derived=板块推导（须一次 Run 明确授权），missing/conflict=UNKNOWN（拒绝判定，
      不得回退推导），空串=调用方未解析（历史路径，RuleSet 保留原推导行为）；
    - ret：HFQ 日收益（研究口径，仅参考，不参与规则判定）。
    canonical_id / exchange 有身份信息时保留，禁止由代码前缀推断。
    """
    date: int                 # YYYYMMDD
    symbol: str
    open: Decimal | None      # Raw 开盘价（执行价基准）；None = 缺失，禁止成交
    high: Decimal | None      # Raw 最高价
    low: Decimal | None       # Raw 最低价
    close: Decimal | None     # Raw 收盘价
    volume: int | None = None   # None=未知，此时仅按 is_suspended 判定；0 视为停牌/无成交
    ret: float | None = None      # HFQ 日收益（研究口径，仅参考）
    mark_price: Decimal | None = None   # 账户盯市估值价（V0.7: Raw close）
    pre_close: Decimal | None = None    # Raw 前收盘价（涨跌停基准）
    limit_up_price: Decimal | None = None
    limit_down_price: Decimal | None = None
    no_limit: bool = False
    trading_days_since_list: int | None = None
    list_date: int | None = None
    is_suspended: bool = False
    is_limit_up: bool = False     # 收盘涨停（参考信息，不参与成交判定）
    is_limit_down: bool = False   # 收盘跌停（参考信息，不参与成交判定）
    is_st: bool = False
    canonical_id: str = ""
    exchange: str = ""
    # 涨跌停规则来源（LIMIT_SOURCE_*）。空串表示调用方没有解析规则，此时
    # RuleSet 保留历史行为（按 pre_close + 板块规则现场推导）；一旦解析过，
    # "missing"/"conflict" 就是明确的 UNKNOWN，RuleSet 不得再自行推导补一个
    # 看似合理的带宽——那等于用假设代替事实。
    limit_rule_source: str = LIMIT_SOURCE_UNRESOLVED

    def __post_init__(self) -> None:
        for name in ("open", "high", "low", "close"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, D(value))
        for name in ("mark_price", "pre_close", "limit_up_price", "limit_down_price"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, D(value))
        if self.volume is not None:
            object.__setattr__(self, "volume", int(self.volume))


# ---------- 输入：策略决策 ----------

@dataclass(frozen=True)
class TargetPortfolio:
    """策略在 decision_date 收盘后给出的目标组合。

    weights: symbol -> 目标权重（0..1，允许所有权重之和 <= 1，剩余为现金）。
    hold: 明确保持现状的持仓集合——不生成任何订单（不调仓、不清仓），
    与「未列出 = 目标权重 0 = 卖出」的默认语义区分，供路径依赖规则表达
    「继续持有」而不产生开盘价与收盘价差异导致的噪声调仓。
    signal_ids: symbol -> 原始 signal_id（可选）。无法唯一关联时留空，
    引擎不猜测信号。引擎在下一交易日按规则执行，不假设 decision_date 当日成交。
    exit_signals: symbol -> (reason, reference_price, stop_price, take_price, trigger_type)。
    策略检测到止盈/止损触发时填写，引擎据此生成带 exit_event_id 的 SELL 订单，
    并在未完全成交时持续重试直到平仓或回测结束。
    trigger_type: "gap" (开盘价越过阈值，以执行日开盘价成交) 或
                  "touch" (盘中触及阈值，以阈值价成交)。
    """
    decision_date: int
    weights: dict[str, float]
    version: str = "unknown"
    signal_ids: dict[str, str] = field(default_factory=dict)
    hold: frozenset[str] = frozenset()
    exit_signals: dict[str, tuple[str, Decimal, Decimal, Decimal, str]] = field(default_factory=dict)
    # 显式目标股数（绝对持仓目标）。出现该键时按股数执行，不再按权重换算，
    # 因此不经过 float 权重 → 股数的精度损失。调用方负责满足整手约束
    # （execution.lot）；引擎不猜测手数。用于 Signal Dataset 的固定手数
    # 分配策略，使研究语义可精确复现。
    target_shares: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.exit_signals:
            object.__setattr__(
                self,
                "exit_signals",
                {
                    symbol: (reason, D(reference), D(stop), D(take), trigger_type)
                    for symbol, (reason, reference, stop, take, trigger_type)
                    in self.exit_signals.items()
                },
            )
    # exit_signals: symbol -> (reason, reference_price, stop_price, take_price, trigger_type)
    # trigger_type: "gap" (开盘越过阈值) 或 "touch" (盘中触及阈值)


# ---------- 订单与成交 ----------

@dataclass(frozen=True)
class Order:
    """由目标仓位推导的订单。status 取值见 ORDER_* 常量。

    requested_shares 为意图，filled_shares 为实际成交；二者独立查询。
    部分成交必须标记 PARTIALLY_FILLED，不得标记 FILLED。
    """
    date: int                 # 执行日（decision_date 的下一交易日）
    symbol: str
    side: str                 # BUY / SELL
    requested_shares: int
    target_weight: float
    status: str = "PENDING"
    reason: str = ""
    order_id: str = ""
    signal_id: str = ""
    decision_date: int = 0
    canonical_id: str = ""
    exchange: str = ""
    filled_shares: int = 0
    exit_event_id: str = ""
    trade_id: str = ""
    decision_reason: str = ""
    trigger_type: str = ""  # gap=开盘越过 touch=盘中触及
    trigger_price: Decimal = Decimal("0")  # touch 触发时的阈值价
    timestamp: datetime | None = None  # 盘中成交时刻，日线为 None

    def __post_init__(self) -> None:
        object.__setattr__(self, "trigger_price", D(self.trigger_price))

    @property
    def shares(self) -> int:
        """兼容旧调用：shares 指请求的股数。实际成交请用 filled_shares。"""
        return self.requested_shares

    @property
    def fully_filled(self) -> bool:
        return self.filled_shares == self.requested_shares and self.filled_shares > 0


@dataclass(frozen=True)
class Fill:
    """实际成交。价格与费用拆分记录，可逐笔复核。

    每条 Fill 必须归属唯一 order_id；没有实际成交不创建 Fill。
    """
    date: int
    symbol: str
    side: str
    shares: int
    price: Decimal            # 含滑点的成交价
    commission: Decimal
    stamp_duty: Decimal
    transfer_fee: Decimal
    slippage: Decimal
    fill_id: str = ""
    order_id: str = ""
    trade_id: str = ""
    exit_event_id: str = ""
    canonical_id: str = ""
    timestamp: datetime | None = None  # 盘中成交时刻，日线为 None
    exchange: str = ""

    def __post_init__(self) -> None:
        for name in ("price", "commission", "stamp_duty", "transfer_fee", "slippage"):
            object.__setattr__(self, name, D(getattr(self, name)))

    @property
    def total_cost(self) -> Decimal:
        return self.commission + self.stamp_duty + self.transfer_fee + self.slippage

    @property
    def net_cash(self) -> Decimal:
        """成交对现金的净影响（买为负，卖为正）。"""
        gross = self.price * self.shares
        fee = self.commission + self.stamp_duty + self.transfer_fee
        return -gross - fee if self.side == "BUY" else gross - fee


# ---------- 交易生命周期 ----------

@dataclass(frozen=True)
class TradeFillAllocation:
    """一笔成交如何进入/退出一段持仓生命周期。

    ENTRY：买入成交分配；EXIT：卖出成交分配。
    一个 Fill 的分配数量不得超过其实际成交数量。
    """
    trade_id: str
    fill_id: str
    allocation_role: str      # ENTRY / EXIT
    allocated_qty: int


@dataclass(frozen=True)
class Trade:
    """同一证券从无持仓到形成持仓，再到持仓完全归零的一段连续生命周期。

    多次买入、多次卖出、部分成交都属于同一段 Trade；完全平仓后重新建仓产生新 Trade。
    OPEN：回测结束仍有剩余持仓；UNRESOLVED：事件关联不完整，无法确认结果。
    不得把 OPEN 伪装成 CLOSED，不得为使报表好看强制平仓。
    """
    trade_id: str
    symbol: str
    canonical_id: str = ""
    exchange: str = ""
    initial_signal_id: str = ""
    opened_date: int = 0
    closed_date: int | None = None
    status: str = "OPEN"      # OPEN / CLOSED / UNRESOLVED
    entry_qty: int = 0
    exit_qty: int = 0
    open_qty: int = 0
    avg_entry_price: Decimal = Decimal("0")
    avg_exit_price: Decimal = Decimal("0")
    gross_pnl: Decimal = Decimal("0")
    net_pnl: Decimal = Decimal("0")
    gross_return: Decimal = Decimal("0")
    net_return: Decimal = Decimal("0")
    total_cost: Decimal = Decimal("0")
    holding_days: int = 0
    exit_reason: str = "OPEN"

    def __post_init__(self) -> None:
        for name in (
            "avg_entry_price", "avg_exit_price", "gross_pnl", "net_pnl",
            "gross_return", "net_return", "total_cost",
        ):
            object.__setattr__(self, name, D(getattr(self, name)))


@dataclass(frozen=True)
class ExitEvent:
    """退出事件：记录一次退出意图的完整生命周期。

    从 pending 开始，成交后转为 complete（或部分成交后 partial），
    回测结束仍未完全平仓则标记为 abandoned。
    """
    exit_event_id: str
    trade_id: str
    decision_date: int        # YYYYMMDD 格式
    reason: str               # STOP_LOSS / TAKE_PROFIT / TARGET_WEIGHT / MANUAL
    reference_price: Decimal
    stop_price: Decimal
    take_price: Decimal
    status: str = "pending"   # pending / partial / complete / abandoned
    trigger_type: str = "gap" # gap=开盘越过阈值 touch=盘中触及阈值
    timestamp: datetime | None = None  # 盘中触发时刻，日线为 None

    def __post_init__(self) -> None:
        for name in ("reference_price", "stop_price", "take_price"):
            object.__setattr__(self, name, D(getattr(self, name)))


# ---------- 账本 ----------

@dataclass(frozen=True)
class LedgerEntry:
    """现金/持仓变化的一笔账本记录。"""
    date: int
    kind: str                 # CASH / BUY / SELL / MARK
    symbol: str = ""
    shares: int = 0
    cash_delta: Decimal = Decimal("0")
    note: str = ""
    timestamp: datetime | None = None  # 盘中时刻（日线为 None）


@dataclass(frozen=True)
class PositionSnapshot:
    """某交易日收盘的实际持仓。"""
    date: int
    symbol: str
    shares: int
    avg_cost: Decimal         # 含买入成本的每股成本
    last_price: Decimal
    market_value: Decimal
    # Round-4 §9.1: True when last_price is NOT the current day's valid Raw
    # mark price (bar missing/unusable → marked at last valid Raw close).
    # Distinguishes a live mark from a stale one explicitly.
    price_stale: bool = False


@dataclass(frozen=True)
class PositionView:
    """决策回调用的持仓视图。

    first_entry_price / first_entry_date 取自当前存活批次中最早批次的
    不含费用买入价与买入日，供路径依赖退出规则（止盈止损）以建仓价为基准。
    分批加仓不改基准；建仓批次全部卖出后以剩余最早批次为准。
    trade_id 在首笔 BUY Fill 时建立，供策略回调直接引用。
    """
    symbol: str
    shares: int
    avg_cost: Decimal         # 含费用移动加权成本
    first_entry_price: Decimal  # 存活最早批次不含费用买入价
    first_entry_date: int     # 该批次买入日（YYYYMMDD）
    sellable_shares: int      # T+1 规则下的当日可卖股数
    trade_id: str = ""        # 首笔 BUY Fill 时建立的 Trade ID

    def __post_init__(self) -> None:
        object.__setattr__(self, "avg_cost", D(self.avg_cost))
        object.__setattr__(self, "first_entry_price", D(self.first_entry_price))


@dataclass(frozen=True)
class EquityPoint:
    """某交易日收盘的组合权益。"""
    date: int
    cash: Decimal
    market_value: Decimal
    total_asset: Decimal
    nav: Decimal
    cumulative_return: Decimal


@dataclass(frozen=True)
class TargetDeviation:
    """目标与实际差异——策略目标未被完全执行的可解释记录。"""
    date: int
    symbol: str
    target_weight: float
    target_shares: int
    filled_shares: int
    reason: str


# ---------- 结果 ----------

@dataclass(frozen=True)
class RunMetadata:
    run_id: str
    engine_version: str
    config: dict[str, Any]
    strategy_version: str = "unknown"
    data_version: str = "unknown"
    fill_policy: str = "T+1 next-open, daily-OHLC simulated"


@dataclass(frozen=True)
class CostSummary:
    commission: Decimal = Decimal("0")
    stamp_duty: Decimal = Decimal("0")
    transfer_fee: Decimal = Decimal("0")
    slippage: Decimal = Decimal("0")

    def __post_init__(self) -> None:
        for name in ("commission", "stamp_duty", "transfer_fee", "slippage"):
            object.__setattr__(self, name, D(getattr(self, name)))

    @property
    def total(self) -> Decimal:
        return self.commission + self.stamp_duty + self.transfer_fee + self.slippage


@dataclass
class BacktestResult:
    """一次回测的完整结果。

    Schema Version 2 在八类结果之上新增 Trades 与 Trade-Fill Allocations，
    并给 Order/Fill 稳定身份。metadata 为 Run Metadata；
    deviations 保留目标组合与实际组合差异。
    """
    metadata: RunMetadata
    equity_curve: list[EquityPoint] = field(default_factory=list)
    positions: list[PositionSnapshot] = field(default_factory=list)
    orders: list[Order] = field(default_factory=list)
    fills: list[Fill] = field(default_factory=list)
    trades: list[Trade] = field(default_factory=list)
    trade_fill_allocations: list[TradeFillAllocation] = field(default_factory=list)
    ledger: list[LedgerEntry] = field(default_factory=list)
    costs: CostSummary = field(default_factory=CostSummary)
    metrics: dict[str, float] = field(default_factory=dict)
    deviations: list[TargetDeviation] = field(default_factory=list)
    exit_events: list = field(default_factory=list)
    disclosure: dict[str, Any] = field(default_factory=dict)
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        from dataclasses import asdict
        return _json_ready(asdict(self))


def result_from_dict(data: dict[str, Any]) -> BacktestResult:
    """从 to_dict()/JSON 还原结果，供 CLI 与跨语言消费使用。

    未知 Schema Version 明确报错；旧版（无版本、无事件身份）标记为版本 0，
    不伪造 Order/Fill/Trade 的历史关联。
    """
    version = int(data.get("schema_version", LEGACY_SCHEMA_VERSION))
    if version not in (LEGACY_SCHEMA_VERSION, SCHEMA_VERSION):
        raise ValueError(
            f"unsupported BacktestResult schema_version: {version}; supported: "
            f"{LEGACY_SCHEMA_VERSION}, {SCHEMA_VERSION}"
        )
    md = data["metadata"]
    metadata = _coerce(RunMetadata, md)
    cost = data.get("costs", {})
    return BacktestResult(
        metadata=metadata,
        equity_curve=[_coerce(EquityPoint, x) for x in data.get("equity_curve", [])],
        positions=[_coerce(PositionSnapshot, x) for x in data.get("positions", [])],
        orders=[_coerce(Order, x, {"shares": "requested_shares"}) for x in data.get("orders", [])],
        fills=[_coerce(Fill, x) for x in data.get("fills", [])],
        trades=[_coerce(Trade, x) for x in data.get("trades", [])],
        trade_fill_allocations=[
            _coerce(TradeFillAllocation, x) for x in data.get("trade_fill_allocations", [])
        ],
        ledger=[_coerce(LedgerEntry, x) for x in data.get("ledger", [])],
        costs=CostSummary(
            commission=cost.get("commission", 0.0),
            stamp_duty=cost.get("stamp_duty", 0.0),
            transfer_fee=cost.get("transfer_fee", 0.0),
            slippage=cost.get("slippage", 0.0),
        ),
        metrics=dict(data.get("metrics", {})),
        deviations=[_coerce(TargetDeviation, x) for x in data.get("deviations", [])],
        exit_events=[_coerce(ExitEvent, x) for x in data.get("exit_events", [])],
        disclosure=dict(data.get("disclosure", {})),
        schema_version=version,
    )
