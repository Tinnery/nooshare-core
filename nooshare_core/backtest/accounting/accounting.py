"""组合账本：现金、持仓批次、成交落账、盯市与净值。

持仓成本采用移动加权平均（含买入费用），与 Strategy 基线一致。
T+1 按「买入批次」判断：每笔买入形成独立 lot，含 bought_date 与成本；
卖出只用已过 T+1 的批次，禁止用「最近一次买入日期」代表全部持仓
（那会错误锁住更早批次，或错误放行当天买入批次）。

账本只记录「实际成交」造成的资金/持仓变化；未成交的目标不进入账本，
只在 TargetDeviation 中体现。

G7.2 Decimal accounting: cash, cost basis, marks, equity and NAV are Decimal
inside this module. The kernel's Fill/Bar event models are still float at the
G7.2 boundary; every value entering the ledger is converted once with ``D`` and
persisted boundaries are quantized with ``q6``. No running balance is stored as
float, so repeated partial fills no longer accumulate binary representation
error.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from nooshare_core.backtest.accounting.money import D, q6
from nooshare_core.backtest.domain.models import (
    Bar,
    EquityPoint,
    Fill,
    LedgerEntry,
    PositionSnapshot,
    PositionView,
)


def _positive_price(value: object | None) -> Decimal | None:
    """Return a finite positive Decimal price, or None. Never invents a value."""
    if value is None:
        return None
    price = D(value)
    if not price.is_finite() or price <= 0:
        return None
    return price


@dataclass
class _Lot:
    """一个买入批次：同一证券同一买入日的持仓块。"""
    shares: int
    cost_basis: Decimal      # 该批次的含费用成本
    bought_date: int
    pure_price: Decimal = Decimal("0")  # 该批次不含费用的买入成交价


@dataclass
class _Position:
    shares: int
    cost_basis: Decimal      # 持仓总成本（含买入费用）
    lots: list[_Lot] = field(default_factory=list)
    trade_id: str = ""       # 首笔 BUY Fill 时建立的 Trade ID

    @property
    def avg_cost(self) -> Decimal:
        return self.cost_basis / self.shares if self.shares else Decimal("0")

    def sellable_shares(self, date: int, enable_t_plus_1: bool) -> int:
        """T+1 可卖股数：按批次买入日判断，不用单一 bought_date。"""
        if not enable_t_plus_1:
            return self.shares
        return sum(lot.shares for lot in self.lots if lot.bought_date < date)

    def consume(self, shares: int) -> Decimal:
        """按 FIFO 批次消耗持仓，返回被消耗批次的成本（移动加权口径由 cost_basis 决定）。

        批次只用于 T+1 判定与数量扣减；成本按移动加权平均扣减以与基线一致。
        """
        avg = self.avg_cost
        removed_cost = avg * shares
        self.cost_basis -= removed_cost
        self.shares -= shares
        left = shares
        for lot in self.lots:
            if left <= 0:
                break
            take = min(lot.shares, left)
            lot.shares -= take
            left -= take
        self.lots = [lot for lot in self.lots if lot.shares > 0]
        if self.shares <= 0:
            self.shares = 0
            self.cost_basis = Decimal("0")
            self.lots = []
        return removed_cost


@dataclass
class Portfolio:
    cash: Decimal
    positions: dict[str, _Position] = field(default_factory=dict)
    ledger: list[LedgerEntry] = field(default_factory=list)
    enable_t_plus_1: bool = True
    # Round-4 §9.1: last valid Raw mark price per symbol. A position held on
    # a day whose bar is missing must be marked at the LAST VALID Raw close,
    # not the cost basis — cost-basis marking fabricates a price jump from
    # the real last close back to the entry cost.
    last_valid_mark: dict[str, Decimal] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.cash = D(self.cash)

    def apply_fill(self, fill: Fill) -> None:
        """把一笔成交落入现金与持仓批次，并写账本。"""
        net_cash = D(fill.net_cash)
        self.cash += net_cash
        if fill.side == "BUY":
            pos = self.positions.get(fill.symbol)
            if pos is None:
                pos = _Position(shares=0, cost_basis=Decimal("0"))
                self.positions[fill.symbol] = pos
            # 首笔 BUY Fill 时建立 Trade ID（后续加仓不改）
            if not pos.trade_id and fill.trade_id:
                pos.trade_id = fill.trade_id
            paid = -net_cash           # 含费用
            pos.cost_basis += paid
            pos.shares += fill.shares
            # 每笔买入形成独立批次，保留真实买入日
            pos.lots.append(_Lot(shares=fill.shares, cost_basis=paid, bought_date=fill.date,
                                 pure_price=D(fill.price)))
        else:  # SELL
            pos = self.positions[fill.symbol]
            pos.consume(fill.shares)
            if pos.shares == 0:
                del self.positions[fill.symbol]
        self.ledger.append(LedgerEntry(
            date=fill.date,
            kind=fill.side,
            symbol=fill.symbol,
            shares=fill.shares,
            cash_delta=q6(net_cash),
            note=f"px={fill.price}",
            timestamp=fill.timestamp,
        ))

    def apply_cash_dividend(
        self, date: int, symbol: str, cash_per_share: Decimal | float, shares: int
    ) -> Decimal:
        """Credit an ex-date cash dividend to the shares held at prior close.

        Called by the kernel before the ex-date's open execution, so a position
        bought on the ex-date itself is not entitled. The amount is unrounded
        in the running cash balance; only the ledger row records 6 decimals.
        Returns the credited Decimal amount.
        """
        per_share = D(cash_per_share)
        if shares <= 0 or per_share <= 0:
            return Decimal("0")
        amount = per_share * shares
        self.cash += amount
        self.ledger.append(LedgerEntry(
            date=date,
            kind="CASH",
            symbol=symbol,
            shares=0,
            cash_delta=q6(amount),
            note=f"cash_dividend per_share={cash_per_share} shares={shares}",
            timestamp=None,
        ))
        return amount

    def apply_bonus_and_capitalization(
        self, listing_id: str, shares_per_share: Decimal | float, date: int
    ) -> int:
        """Apply bonus shares or capitalization issue to held position.

        Increases share count while keeping total cost unchanged (unit cost
        is diluted). Called on ex-date before market open.

        Args:
            listing_id: The symbol held
            shares_per_share: Ratio of new shares per existing share (e.g. 0.3 for 10-for-3)
            date: Ex-date (int format YYYYMMDD)

        Returns:
            Number of new shares added
        """
        pos = self.positions.get(listing_id)
        if not pos or pos.shares <= 0:
            return 0

        ratio = D(str(shares_per_share))
        if ratio <= 0:
            return 0

        old_shares = pos.shares
        new_shares = int(old_shares * ratio)  # Floor to integer
        if new_shares <= 0:
            return 0

        # Update position: increase shares, keep total cost unchanged
        # (unit cost will be diluted automatically when queried)
        pos.shares += new_shares

        # Update FIFO lots: add new lot with zero cost basis
        # (total cost unchanged, so new shares have 0 cost per share)
        new_lot = _Lot(
            shares=new_shares,
            cost_basis=Decimal('0'),  # Zero cost basis for bonus shares
            bought_date=date,
            pure_price=Decimal('0'),
        )
        pos.lots.append(new_lot)

        # Record in ledger
        self.ledger.append(LedgerEntry(
            date=date,
            kind='ADJUSTMENT',
            symbol=listing_id,
            shares=new_shares,
            cash_delta=Decimal('0'),
            note=f'bonus_and_capitalization ratio={shares_per_share} old={old_shares} new={new_shares}',
            timestamp=None,
        ))

        return new_shares

    def sellable_shares(self, symbol: str, date: int) -> int:
        pos = self.positions.get(symbol)
        return pos.sellable_shares(date, self.enable_t_plus_1) if pos else 0

    def bought_today(self, symbol: str, date: int) -> bool:
        """兼容旧调用：当天是否有买入批次。新逻辑请用 sellable_shares。"""
        pos = self.positions.get(symbol)
        return bool(pos and any(lot.bought_date == date for lot in pos.lots))

    def shares_of(self, symbol: str) -> int:
        pos = self.positions.get(symbol)
        return pos.shares if pos else 0

    def position_views(self, date: int) -> list[PositionView]:
        """产出决策回调用的持仓视图（存活最早批次 + T+1 可卖数 + trade_id）。

        lots 由 FIFO 消费保持按买入日有序，首个批次即存活最早批次。
        """
        views: list[PositionView] = []
        for symbol, pos in sorted(self.positions.items()):
            first = pos.lots[0] if pos.lots else None
            views.append(PositionView(
                symbol=symbol,
                shares=pos.shares,
                avg_cost=q6(pos.avg_cost),
                first_entry_price=q6(first.pure_price) if first else q6(pos.avg_cost),
                first_entry_date=first.bought_date if first else date,
                sellable_shares=self.sellable_shares(symbol, date),
                trade_id=pos.trade_id,
            ))
        return views

    def mark(
        self,
        date: int,
        bars: dict[str, Bar],
        initial_cash: Decimal | float,
        timestamp: datetime | None = None,
    ) -> tuple[EquityPoint, list[PositionSnapshot]]:
        """按收盘价盯市，产出权益点与持仓快照。

        盯市价格来源（round-4 §9.1 契约）：
          1. 当日有效 Raw mark_price / Raw close —— 权威价格，并记录为该
             持仓的 last_valid_mark；
          2. 当日无 Bar（停牌/缺失行情）—— 使用该持仓最近一次有效 Raw
             close 盯市（陈旧但真实的价格），绝不回退到持仓成本：成本回退
             会把账户估值从真实最后收盘价人为拉回建仓成本，制造虚假价格
             跳变；快照 price_stale=True 显式区分陈旧盯市；
          3. 从未取得过有效价格 —— 显式失败。持仓只能由成交建立，成交必须
             发生在有行情的日期，该状态意味着上游数据损坏，静默按成本
             伪造估值不可接受。
        """
        market_value = Decimal("0")
        snaps: list[PositionSnapshot] = []
        for symbol, pos in sorted(self.positions.items()):
            bar = bars.get(symbol)
            # V0.7（X5-B）：mark_price 为账户盯市估值价，上游必须传 Raw close；
            # 缺失时回退 Raw close。禁止用 HFQ 价盯市——绝对 HFQ 价内含
            # 上市以来全部复权因子。
            px = None
            if bar is not None:
                px = _positive_price(bar.mark_price)
                if px is None:
                    px = _positive_price(bar.close)
            # price_stale 语义（round-5 纠偏）：只有实际使用历史 last_valid_mark
            # 时才算陈旧。当日 Bar 存在、mark_price 无效但 Raw close 有效时，
            # 用的是当日真实价格，不得误标 stale。
            used_today = px is not None
            if used_today:
                self.last_valid_mark[symbol] = px
            else:
                px = self.last_valid_mark.get(symbol)
                if px is None:
                    raise ValueError(
                        f"mark({date}): 持仓 {symbol} 无当日行情且从未取得过"
                        f"有效盯市价格；上游数据损坏，拒绝静默按成本伪造估值"
                    )
            mv = px * pos.shares
            market_value += mv
            snaps.append(PositionSnapshot(
                date=date, symbol=symbol, shares=pos.shares,
                avg_cost=q6(pos.avg_cost), last_price=px,
                market_value=q6(mv),
                price_stale=not used_today,
            ))
        initial = D(initial_cash)
        total = self.cash + market_value
        nav = total / initial if initial else Decimal("0")
        point = EquityPoint(
            date=date,
            cash=q6(self.cash),
            market_value=q6(market_value),
            total_asset=q6(total),
            nav=q6(nav),
            cumulative_return=q6(nav - 1),
        )
        self.ledger.append(LedgerEntry(
            date=date, kind="MARK", cash_delta=Decimal("0"),
            note=f"total={point.total_asset} nav={point.nav}",
            timestamp=timestamp,
        ))
        return point, snaps
