"""P0 核心数据模型

日线粒度的最小模型集，支持单证券回测。
"""
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from types import MappingProxyType


class SignalAction(str, Enum):
    """信号动作"""
    ENTRY = "ENTRY"
    EXIT = "EXIT"
    HOLD = "HOLD"


class OrderSide(str, Enum):
    """订单方向"""
    BUY = "BUY"
    SELL = "SELL"


class OrderStatus(str, Enum):
    """订单状态"""
    PENDING = "PENDING"
    FILLED = "FILLED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"


@dataclass(frozen=True)
class Bar:
    """日线 Bar
    
    不可变数据，表示一个交易日的 OHLCV。
    """
    listing_id: str
    trade_date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    
    def __post_init__(self):
        # 确保数值类型正确
        object.__setattr__(self, 'open', Decimal(str(self.open)))
        object.__setattr__(self, 'high', Decimal(str(self.high)))
        object.__setattr__(self, 'low', Decimal(str(self.low)))
        object.__setattr__(self, 'close', Decimal(str(self.close)))


@dataclass(frozen=True)
class Signal:
    """策略信号
    
    由 Strategy Plugin 产生，表示研究观察。
    Signal 不自动生成订单，不修改账户状态。
    """
    strategy_run_id: str
    listing_id: str
    signal_date: date  # 决策日期
    action: SignalAction
    score: float | None = None  # 信号强度/评分
    reason: str | None = None  # 信号原因
    
    def content_hash(self) -> str:
        """计算信号内容哈希"""
        data = {
            "strategy_run_id": self.strategy_run_id,
            "listing_id": self.listing_id,
            "signal_date": self.signal_date.isoformat(),
            "action": self.action.value,
            "score": self.score,
            "reason": self.reason,
        }
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


@dataclass
class Order:
    """订单
    
    由 Portfolio Executor 根据 Signal 产生。
    """
    order_id: str
    backtest_run_id: str
    listing_id: str
    side: OrderSide
    quantity: int
    order_date: date  # 下单日期（决策日）
    eligible_date: date  # 可执行日期（次日）
    price: Decimal | None = None  # 成交价格（执行时确定）
    status: OrderStatus = OrderStatus.PENDING
    filled_quantity: int = 0
    created_at: datetime = field(default_factory=datetime.utcnow)
    
    @property
    def leaves_quantity(self) -> int:
        """剩余数量"""
        return self.quantity - self.filled_quantity


@dataclass
class Fill:
    """成交
    
    订单的实际成交记录。
    """
    fill_id: str
    order_id: str
    listing_id: str
    side: OrderSide
    quantity: int
    price: Decimal
    fill_date: date  # 成交日期
    commission: Decimal = Decimal("0")  # P0 零费用
    
    def __post_init__(self):
        object.__setattr__(self, 'price', Decimal(str(self.price)))
        object.__setattr__(self, 'commission', Decimal(str(self.commission)))
    
    @property
    def cost(self) -> Decimal:
        """成交成本（买入为正，卖出为负）"""
        if self.side == OrderSide.BUY:
            return self.quantity * self.price + self.commission
        else:
            return -(self.quantity * self.price - self.commission)


@dataclass
class Position:
    """持仓
    
    某个证券的当前持仓状态。
    """
    listing_id: str
    quantity: int = 0
    average_cost: Decimal = Decimal("0")  # 平均成本
    realized_pnl: Decimal = Decimal("0")  # 已实现盈亏
    
    def market_value(self, price: Decimal) -> Decimal:
        """按当前价格计算市值"""
        return self.quantity * price
    
    def unrealized_pnl(self, price: Decimal) -> Decimal:
        """未实现盈亏"""
        if self.quantity == 0:
            return Decimal("0")
        return self.quantity * (price - self.average_cost)


@dataclass
class CashLedgerEntry:
    """现金账本条目"""
    entry_id: str
    backtest_run_id: str
    entry_date: date
    amount: Decimal  # 正数为收入，负数为支出
    description: str
    reference_type: str  # "fill" | "initial" | "adjustment"
    reference_id: str | None = None  # 关联的 fill_id 等


@dataclass(frozen=True)
class PositionView:
    """Immutable account view of one listing, handed to a Plugin (contract v3).

    Every number is a copy taken from the Host's ledger at the decision close;
    the Plugin can read it but holds no reference to mutable account state.

    Price basis (matrix.md §8.2): ``average_cost``, ``first_entry_price`` and
    ``mark_price`` are Raw execution-basis values, the same basis the ledger
    keeps. They are deliberately NOT the HFQ research series a Plugin sees in
    its ``DecisionContext``: a PnL computed as ``mark_price / average_cost``
    is therefore basis-consistent.

    ``sellable_shares`` is the T+1 quantity: shares whose buy lot settled on an
    earlier trading day. ``quantity`` is the full holding.
    """

    listing_id: str
    quantity: int
    average_cost: Decimal
    first_entry_price: Decimal
    first_entry_date: date | None
    sellable_shares: int
    # ``None`` means the Host did not hand out this number at this decision
    # point. It is never replaced by a fabricated 0.
    realized_pnl: Decimal | None = None
    mark_price: Decimal | None = None
    # Kernel trade id established at the first BUY fill ("" when unknown).
    trade_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "average_cost", Decimal(str(self.average_cost)))
        object.__setattr__(
            self, "first_entry_price", Decimal(str(self.first_entry_price))
        )
        if self.realized_pnl is not None:
            object.__setattr__(self, "realized_pnl", Decimal(str(self.realized_pnl)))
        if self.mark_price is not None:
            object.__setattr__(self, "mark_price", Decimal(str(self.mark_price)))
        if self.quantity < 0 or self.sellable_shares < 0:
            raise ValueError("position quantities must be >= 0")
        if self.sellable_shares > self.quantity:
            raise ValueError(
                "sellable_shares cannot exceed quantity: "
                f"{self.sellable_shares} > {self.quantity}"
            )

    def market_value(self) -> Decimal | None:
        """Raw-mark market value, or None when the listing has no mark today."""
        if self.mark_price is None:
            return None
        return Decimal(self.quantity) * self.mark_price

    def unrealized_pnl(self) -> Decimal | None:
        if self.mark_price is None:
            return None
        if self.quantity == 0:
            return Decimal("0")
        return Decimal(self.quantity) * (self.mark_price - self.average_cost)


def _freeze_position(value: Position | PositionView) -> PositionView:
    """Copy a mutable ``Position`` into a frozen ``PositionView``.

    The copy is the isolation boundary: the ledger keeps its mutable object and
    the Plugin receives an independent frozen value. ``sellable_shares`` defaults
    to ``quantity`` because a bare ``Position`` carries no lot information; the
    Host adapter that knows the lots always supplies the real number.
    """
    if isinstance(value, PositionView):
        return value
    return PositionView(
        listing_id=value.listing_id,
        quantity=int(value.quantity),
        average_cost=value.average_cost,
        first_entry_price=value.average_cost,
        first_entry_date=None,
        sellable_shares=int(value.quantity),
        realized_pnl=value.realized_pnl,
        trade_id="",
    )


@dataclass(frozen=True)
class PortfolioSnapshot:
    """组合快照（只读视图）

    某个时点的组合状态。不可变，防止 Plugin 意外修改 Host 内部状态。
    ``positions`` 在构造时被复制为 ``MappingProxyType[str, PositionView]``：
    传入可变 ``dict`` / ``Position`` 也会被冻结成独立副本，Plugin 拿不到
    Host 账本内部对象的引用。
    """

    backtest_run_id: str
    snapshot_date: date
    cash: Decimal
    positions: Mapping[str, Position | PositionView]  # listing_id -> PositionView

    def __post_init__(self) -> None:
        object.__setattr__(self, "cash", Decimal(str(self.cash)))
        frozen = {
            str(listing_id): _freeze_position(position)
            for listing_id, position in self.positions.items()
        }
        object.__setattr__(self, "positions", MappingProxyType(frozen))

    def total_equity(self, prices: dict[str, Decimal]) -> Decimal:
        """总权益 = 现金 + 持仓市值"""
        market_value = sum(
            (
                Decimal(position.quantity)
                * Decimal(prices.get(listing_id, Decimal("0")))
                for listing_id, position in self.positions.items()
            ),
            Decimal("0"),
        )
        return self.cash + market_value


@dataclass
class StrategyRunRef:
    """StrategyRun 引用
    
    BacktestRun 记录所消费的 StrategyRun 身份。
    """
    strategy_run_id: str
    schema_version: str
    content_hash: str  # Signal Dataset 内容哈希
    plugin_artifact_hash: str | None = None
    strategy_repo_commit: str | None = None
    # Plugin Contract identity recorded by Strategy on the StrategyRun. The
    # Host reads it to decide whether the pinned artifact may be asked for
    # ``manage_positions`` (contract v3) or is signal-only (v1 / v2).
    contract_version: str | None = None
    plugin_id: str | None = None
    plugin_version: str | None = None


@dataclass
class BacktestRun:
    """回测运行记录
    
    记录一次完整的回测运行，包括输入证据和结果。
    """
    backtest_run_id: str
    strategy_run_ref: StrategyRunRef
    initial_cash: Decimal
    start_date: date
    end_date: date
    created_at: datetime = field(default_factory=datetime.utcnow)
    
    # 结果摘要
    final_cash: Decimal | None = None
    final_equity: Decimal | None = None
    total_return: Decimal | None = None
    
    # 输入证据
    market_data_fingerprint: str | None = None
    signal_dataset_fingerprint: str | None = None
    
    def __post_init__(self):
        object.__setattr__(self, 'initial_cash', Decimal(str(self.initial_cash)))


# ============================================================================
# Trade Intent (Plugin Contract v3)
# ============================================================================


class IntentType(str, Enum):
    """Trade Intent 类型
    
    Plugin 返回的持仓管理意图，由 Backtest Host 转换为执行层订单。
    """
    EXIT = "EXIT"    # 退出持仓
    HOLD = "HOLD"    # 继续持有


@dataclass(frozen=True)
class TradeIntent:
    """交易意图 (Plugin Contract v3)
    
    Plugin 通过 manage_positions() 返回的持仓管理意图。
    这是策略层的语义表达，不是执行层的订单。
    
    Attributes:
        intent_type: EXIT 或 HOLD
        listing_id: 标的代码
        reason: 退出/持有原因（可选，用于审计和分析）
        priority: 优先级（可选，用于多意图冲突时的排序）
    
    注意：
    - 不携带 Order ID、Fill ID
    - 不直接创建订单
    - 由 Backtest Host 根据真实持仓和 T+1 规则转换为 Order
    """
    intent_type: IntentType
    listing_id: str
    reason: str | None = None
    priority: int = 0
    
    def __post_init__(self):
        # frozen dataclass 需要使用 object.__setattr__
        if isinstance(self.intent_type, str):
            object.__setattr__(self, 'intent_type', IntentType(self.intent_type))
        if not self.listing_id:
            raise ValueError("TradeIntent.listing_id must be a non-empty listing id")
        if self.reason is not None and not isinstance(self.reason, str):
            raise ValueError("TradeIntent.reason must be a str or None")
