"""A 股交易成本模型。

与 nooshare-strategy 基线 CostModel 口径逐位对齐：
    buy(px)  = px * (1 + slippage_bp*BP) * (1 + commission_bp*BP)
    sell(px) = px * (1 - slippage_bp*BP) * (1 - (commission_bp + stamp_bp)*BP)
其中滑点包含在成交价里，佣金/印花税作为显式费用列示。
默认 2.5bp 佣金双边、5bp 印花税卖出、5bp 滑点双边（与基线默认一致）。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from nooshare_core.backtest.accounting.money import D, q6

BP = 1e-4


@dataclass(frozen=True)
class CostModel:
    commission_bp: float = 2.5
    stamp_bp: float = 5.0
    slippage_bp: float = 5.0
    transfer_bp: float = 0.0     # 过户费（沪深双边），默认 0，可按口径开启

    def _decimal_bp(self, value: float) -> Decimal:
        return D(value) * D(BP)

    def buy_price_decimal(self, px: Decimal | float | int) -> Decimal:
        """Decimal equivalent of ``buy_price`` without float rounding."""
        price = D(px)
        return price * (1 + self._decimal_bp(self.slippage_bp)) * (
            1 + self._decimal_bp(self.commission_bp)
        )

    def sell_price_decimal(self, px: Decimal | float | int) -> Decimal:
        """Decimal equivalent of ``sell_price`` without float rounding."""
        price = D(px)
        return price * (1 - self._decimal_bp(self.slippage_bp)) * (
            1 - self._decimal_bp(self.commission_bp + self.stamp_bp)
        )

    def breakdown_decimal(
        self, px: Decimal | float | int, shares: int, side: str
    ) -> dict[str, Decimal]:
        """Decimal breakdown with q6 at the persisted cost boundary."""
        raw = D(px)
        if side == "BUY":
            slip_px = q6(raw * (1 + self._decimal_bp(self.slippage_bp)))
        else:
            slip_px = q6(raw * (1 - self._decimal_bp(self.slippage_bp)))
        gross = slip_px * shares
        commission = q6(gross * self._decimal_bp(self.commission_bp))
        stamp = q6(gross * self._decimal_bp(self.stamp_bp)) if side == "SELL" else Decimal("0")
        transfer = q6(gross * self._decimal_bp(self.transfer_bp))
        slippage = q6(abs(slip_px - raw) * shares)
        return {
            "price": slip_px,
            "commission": commission,
            "stamp_duty": stamp,
            "transfer_fee": transfer,
            "slippage": slippage,
        }

    def buy_price(self, px: float) -> float:
        """含滑点与佣金的等效买入价（基线 buy 公式）。"""
        return px * (1 + self.slippage_bp * BP) * (1 + self.commission_bp * BP)

    def sell_price(self, px: float) -> float:
        """扣除滑点、佣金、印花税后的等效卖出价（基线 sell 公式）。"""
        return px * (1 - self.slippage_bp * BP) * (1 - (self.commission_bp + self.stamp_bp) * BP)

    def breakdown(
        self, px: Decimal | float | int, shares: int, side: str
    ) -> dict[str, Decimal]:
        """Decimal execution breakdown used by the canonical Fill path.

        The old float implementation is intentionally gone: a Fill is an
        execution fact, so its price and every fee component are Decimal. q6 is
        applied at this persisted boundary, never to the running cash balance.
        """
        return self.breakdown_decimal(px, shares, side)
