"""A 股交易规则（按执行日适用，V0.4 Raw 开盘语义）。

核心变化（对照 design implementation-docs/nooshare-backtest/execution-model.md）：
- 判定基于执行日**开盘状态**：开盘涨停不可买、开盘跌停不可卖；
  收盘触板（is_limit_up/is_limit_down）仅参考信息，不再用于开盘订单判定；
- 移除 fake_gap_limit 假跳空阻断（合法市场波动不是不可成交；数据异常检测
  以后作为独立数据质量层实现，不混入交易规则）；
- ST 禁买为**策略股票池政策**（enable_st_filter），不是交易所申报限制；
- 次日高开阈值（max_gap_up_pct）为可选执行层通用规则：Raw open 相对
  Raw pre_close 高开超过阈值时拒买；默认 None=关闭，关闭时零行为差异；
- 停牌五态：NO_MARKET_DATA / LISTING_NOT_STARTED / SUSPENDED / ZERO_VOLUME，
  外加 T+1 与 NO_SELLABLE_POSITION 在账务层判定；
- LimitRuleResolver 按执行日解析涨跌幅规则（pit 表优先，derived 补充缺口）。

规则只输出「可否 + 原因」，不改动数据。原因字符串进入 Order.reason /
TargetDeviation.reason，保证未成交可解释。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from nooshare_core.backtest.accounting.money import D, q2
from nooshare_core.backtest.domain.models import (
    LIMIT_SOURCE_CONFLICT,
    LIMIT_SOURCE_MISSING,
    Bar,
)

ALLOW = ""
R_NO_DATA = "NO_MARKET_DATA"
R_NOT_LISTED = "LISTING_NOT_STARTED"
R_SUSPENDED = "SUSPENDED"
R_ZERO_VOLUME = "ZERO_VOLUME"
R_OPEN_LIMIT_UP = "OPEN_LIMIT_UP"
R_OPEN_LIMIT_DOWN = "OPEN_LIMIT_DOWN"
R_ST = "ST"                 # 语义：策略股票池政策过滤（非交易所限制）
R_GAP_UP_TOO_HIGH = "GAP_UP_TOO_HIGH"              # 高开超过 max_gap_up_pct
R_GAP_REFERENCE_UNKNOWN = "GAP_REFERENCE_UNKNOWN"  # 高开规则的 Raw 参考价不可用
R_T_PLUS_1 = "T_PLUS_1"
R_NO_SELLABLE = "NO_SELLABLE_POSITION"
R_LIMIT_REF_UNKNOWN = "LIMIT_REFERENCE_UNKNOWN"
R_LIMIT_RULE_MISSING = "LIMIT_RULE_MISSING"
# 不可判定原因的区别：LIMIT_REFERENCE_UNKNOWN 是缺前收盘价（算不出带宽），
# LIMIT_RULE_MISSING 是缺规则事实（不知道该用哪个带宽，或 PIT 区间互相冲突）。
# 两者都拒单，但修复责任不同：前者找 Ingestion 补 prev_close，后者补 PIT 覆盖。
_UNRESOLVABLE_LIMIT_SOURCES = (LIMIT_SOURCE_MISSING, LIMIT_SOURCE_CONFLICT)

# 涨跌停价相等判定容差：价格按 2 位小数舍入，1e-4 覆盖浮点表示误差。
LIMIT_PRICE_EPS = Decimal("0.0001")


@dataclass(frozen=True)
class LimitRule:
    """单次规则解析结果。ratio 为涨跌幅比例（0.10 = 10%）。

    source: 'pit_table'（来自 market.listing_price_limit）或 'derived'
    （官方规则编码，覆盖 PIT 表缺口；Phase 0 真实样本手算验证）。
    """
    ratio: float
    no_limit: bool = False
    source: str = "derived"


@dataclass(frozen=True)
class LimitRuleResolver:
    """按执行日解析涨跌幅规则。

    pit_rules: {(exchange, security_type): (ratio, effective_from_int)}，
    由调用方从 market.listing_price_limit 加载传入。Backtest 是纯计算库，不连库。

    security_type 由代码前缀显式推断（canonical_symbol 无 board 列，Phase 0
    记录在案；推断集中在本类单一实现，禁止散落）：
      exchange=='bj' -> bse；code 前缀 '68' -> star_market；
      code 前缀 '30' -> chi_next；其余 -> main_board。

    derived 规则（官方规则 + Phase 0 样本验证）：
      - 主板 ST（风险警示）5%（沪深交易所 2026-07-06 同日起主板风险警示调整为 10%）；
        SZ 依据：ST 量化取证报告（design implementation-docs，2026-11-27）证实
        ju.limit_ratio 在 SZ 主板 ST 区间 2026-07-06 后实测 10.0（6,317 证券日）；
      - BSE 30%（样本 bj920002 2025-02-26 收盘 188.50 = 145×1.30 手算验证）；
      - IPO 无涨跌幅限制期：主板上市首日、STAR/ChiNext 前 5 个交易日、
        BSE 上市首日（样本 600930 首日 +30.5%、601026 +19.8%）。
    """

    ST_MAIN_10PCT_DATE: int = 20260706   # 沪深主板风险警示 5% -> 10%（双所同日生效）
    IPO_NO_LIMIT_DAYS: dict = field(default_factory=lambda: {
        "main_board": 1, "star_market": 5, "chi_next": 5, "bse": 1,
    })
    pit_rules: dict = field(default_factory=dict)

    @staticmethod
    def security_type(exchange: str, code: str) -> str:
        exch = (exchange or "").lower()
        if exch == "bj":
            return "bse"
        c = code or ""
        if c.startswith("68"):
            return "star_market"
        if c.startswith("30"):
            return "chi_next"
        return "main_board"

    def resolve(
        self,
        exchange: str,
        code: str,
        is_st: bool,
        exec_date: int,
        trading_days_since_list: int | None,
    ) -> LimitRule:
        """按执行日返回适用的涨跌幅规则。"""
        stype = self.security_type(exchange, code)

        # 1) IPO 无涨跌幅限制期（上市后前 N 个交易日，按交易日历计数）
        if trading_days_since_list is not None:
            n = self.IPO_NO_LIMIT_DAYS.get(stype, 1)
            if trading_days_since_list <= n:
                return LimitRule(ratio=0.0, no_limit=True, source="derived")

        # 2) ST 状态：PIT 表当前无 ST 维度（Phase 0 记录在案），ST 规则走 derived。
        #    未来 limit_rule_pit 扩充 ST 维度后，这里改为 PIT 优先。
        if is_st:
            ratio, source = self._derive(exchange, stype, True, exec_date)
            return LimitRule(ratio=ratio, no_limit=False, source=source)

        # 3) PIT 表优先（按生效日过滤，取最晚生效且 <= exec_date 的规则）
        pit = self._pit_lookup(exchange.lower(), stype, exec_date)
        if pit is not None:
            ratio, source = pit, "pit_table"
        else:
            # 4) derived 补充 PIT 缺口
            ratio, source = self._derive(exchange, stype, is_st, exec_date)
        return LimitRule(ratio=ratio, no_limit=False, source=source)

    def _pit_lookup(
        self, exchange: str, stype: str, exec_date: int,
    ) -> float | None:
        best: tuple[int, float] | None = None
        for (ex, st), (ratio, eff_from) in self.pit_rules.items():
            if ex == exchange and st == stype and eff_from <= exec_date:
                if best is None or eff_from > best[0]:
                    best = (eff_from, ratio)
        return best[1] if best else None

    def _derive(
        self, exchange: str, stype: str, is_st: bool, exec_date: int,
    ) -> tuple[float, str]:
        if stype == "bse":
            return 0.30, "derived"
        if stype in ("star_market", "chi_next"):
            return 0.20, "derived"
        # 主板
        if is_st:
            if exec_date >= self.ST_MAIN_10PCT_DATE:
                # 2026-07-06 双所生效：SH 公告调整；SZ 由 ju.limit_ratio 数据证实同日生效
                return 0.10, "derived"
            return 0.05, "derived"
        return 0.10, "derived"


def limit_prices_decimal(
    pre_close: Decimal | float | None,
    rule: LimitRule,
) -> tuple[Decimal | None, Decimal | None]:
    """Decimal price-limit calculation; q2 is the published-price boundary."""
    if rule.no_limit or pre_close is None:
        return None, None
    price = D(pre_close)
    if price <= 0:
        return None, None
    ratio = D(rule.ratio)
    return q2(price * (1 + ratio)), q2(price * (1 - ratio))


def limit_prices(
    pre_close: float | None,
    rule: LimitRule,
) -> tuple[float | None, float | None]:
    """由 Raw 前收盘价与规则计算涨跌停价（A 股按 2 位小数四舍五入）。"""
    lu, ld = limit_prices_decimal(pre_close, rule)
    return (
        None if lu is None else float(lu),
        None if ld is None else float(ld),
    )


@dataclass(frozen=True)
class RuleSet:
    """执行判定规则集。

    enable_st_filter：策略股票池政策——ST 股票是否允许买入由策略声明，
    不是交易所限制。卖出不受影响。
    enable_t_plus_1：A 股 T+1 规则开关（Fixture 测试可关闭）。
    limit_resolver：涨跌幅规则解析器（按执行日）。
    max_gap_up_pct：次日买入高开阈值（0.05 = 高开超过 5% 拒买）；None
      （默认）关闭该规则，行为与引入本规则前一致。判定用执行日 Raw bar 的
      open 与 pre_close 同口径比较；除权日 pre_close 已是交易所参考价，
      不二次调整。Decimal 比较，等于阈值放行，参考价不可用则保守拒单。
    """
    enable_t_plus_1: bool = True
    enable_st_filter: bool = True
    limit_resolver: LimitRuleResolver = field(default_factory=LimitRuleResolver)
    max_gap_up_pct: float | None = None

    def __post_init__(self) -> None:
        """校验高开阈值：None 关闭；否则为 [0, 1] 内的有限数（0 表示任何高开都拒）。"""
        pct = self.max_gap_up_pct
        if pct is None:
            return
        if isinstance(pct, bool) or not isinstance(pct, (int, float, Decimal)):
            raise TypeError(
                f"max_gap_up_pct must be a number in [0, 1] or None, got {pct!r}"
            )
        value = D(pct)
        if not value.is_finite() or value < 0 or value > 1:
            raise ValueError(
                f"max_gap_up_pct must be a finite number in [0, 1], got {pct!r}"
            )

    def _no_trade_day(self, bar: Bar) -> str:
        """不可交易日判定：未上市 / 停牌 / 零成交 / 无行情。"""
        if bar is None:
            return R_NO_DATA
        if bar.open is None:
            return R_NO_DATA
        if bar.list_date is not None and bar.date < bar.list_date:
            return R_NOT_LISTED
        if bar.is_suspended:
            return R_SUSPENDED
        if bar.volume is not None and bar.volume <= 0:
            return R_ZERO_VOLUME
        return ALLOW

    def _effective_limit(self, bar: Bar) -> tuple[Decimal | None, Decimal | None, bool]:
        """取得执行日有效涨跌停价。

        V0.5 修复（Phase C）：真实 Strategy→Engine 路径的 Bar 不含
        limit_up_price/limit_down_price（Strategy 不重复实现规则）。
        RuleSet 作为规则权威，在此用 LimitRuleResolver 按执行日计算：
          - Bar 已带限价（手工 Fixture / 特殊调用）优先使用；
          - Bar 的规则来源已被解析为 missing/conflict 时**不推导**：无覆盖行
            等于 UNKNOWN（market.listing_price_limit 的数据契约），用板块前缀
            补一个带宽就是拿假设当事实；
          - 否则用 (exchange, canonical_id, is_st, date, listing day,
            raw pre_close) 现场解析，规则由 Resolver 单一实现。
        """
        if bar.limit_rule_source in _UNRESOLVABLE_LIMIT_SOURCES:
            return None, None, False
        no_limit = bar.no_limit
        lu, ld = bar.limit_up_price, bar.limit_down_price
        if (lu is None and ld is None) and not no_limit and bar.pre_close is not None:
            rule = self.limit_resolver.resolve(
                exchange=bar.exchange,
                code=bar.canonical_id or (bar.symbol[2:] if len(bar.symbol) > 2 else ""),
                is_st=bar.is_st,
                exec_date=bar.date,
                trading_days_since_list=bar.trading_days_since_list,
            )
            lu, ld = limit_prices_decimal(bar.pre_close, rule)
            no_limit = rule.no_limit
        return lu, ld, no_limit

    def _unresolved_limit_reason(self, bar: Bar) -> str:
        """区分「缺参考价」与「缺规则事实」——两者都拒单，修复责任不同。"""
        return (
            R_LIMIT_RULE_MISSING
            if bar.limit_rule_source in _UNRESOLVABLE_LIMIT_SOURCES
            else R_LIMIT_REF_UNKNOWN
        )

    def _open_limit(self, bar: Bar, side: str) -> str:
        """开盘涨跌停判定（NEXT_OPEN 语义，不用收盘标记）。

        no_limit 日（IPO 初期等）跳过判定。
        V0.7 P0-4：涨跌停价不可判定（pre_close 缺失且 Bar 未预填限价）
        时保守拒绝 LIMIT_REFERENCE_UNKNOWN——开盘可能处于涨跌停锁定，
        放行会以不真实的开盘价成交（买入穿涨停 / 卖出穿跌停）。
        规则事实缺失或冲突时拒绝 LIMIT_RULE_MISSING，同样是保守拒绝。
        宁可不交易，不可假交易。

        口径披露：判定只看执行日**开盘**时点（日线粒度无法知道盘中是否开板），
        因此「开盘涨停、盘中开板」在本模型里买不到，属已知的保守偏差；
        Run Manifest 以 limit_check_point=open 披露该口径。
        """
        lu, ld, no_limit = self._effective_limit(bar)
        if no_limit:
            return ALLOW
        if side == "BUY":
            if lu is None:
                return self._unresolved_limit_reason(bar)
            if bar.open >= lu - LIMIT_PRICE_EPS:
                return R_OPEN_LIMIT_UP
        if side == "SELL":
            if ld is None:
                return self._unresolved_limit_reason(bar)
            if bar.open <= ld + LIMIT_PRICE_EPS:
                return R_OPEN_LIMIT_DOWN
        return ALLOW

    def _gap_up(self, bar: Bar) -> str:
        """次日高开阈值判定（仅买入，Raw 口径，Decimal 精确比较）。

        pre_close 取执行日 Raw bar 的上一可用 Raw 收盘（除权日已被
        reference_price_on_ex_date_decimal 调整为除权参考价，不二次调整）；
        open 同为 Raw 市场事实，也是 create_fill 的实际成交价口径。
        含佣金的 eff_px 只用于计算可买股数，随成本模型漂移，不能作判定基准。
        等于阈值放行；pre_close 缺失或 <= 0 时保守拒单（参考价未知）。
        """
        if self.max_gap_up_pct is None:
            return ALLOW
        if bar.open is None or bar.pre_close is None:
            return R_GAP_REFERENCE_UNKNOWN
        pre_close = D(bar.pre_close)
        if pre_close <= 0:
            return R_GAP_REFERENCE_UNKNOWN
        threshold = pre_close * (D(1) + D(self.max_gap_up_pct))
        return R_GAP_UP_TOO_HIGH if D(bar.open) > threshold else ALLOW

    def can_buy(self, bar: Bar | None) -> str:
        blocked = self._no_trade_day(bar)
        if blocked:
            return blocked
        # 规则顺序：停牌/开盘涨停/ST 的既有 reason 优先，gap 规则最后判定。
        return self._open_limit(bar, "BUY") or (
            R_ST if self.enable_st_filter and bar.is_st else ALLOW
        ) or self._gap_up(bar)

    def can_sell(
        self, bar: Bar | None, sellable_shares: int, total_shares: int,
    ) -> str:
        """卖出判定。sellable_shares/total_shares 由账务层（T+1 批次）给出。"""
        if total_shares <= 0:
            return R_NO_SELLABLE
        if self.enable_t_plus_1 and sellable_shares <= 0:
            return R_T_PLUS_1
        blocked = self._no_trade_day(bar)
        if blocked:
            return blocked
        return self._open_limit(bar, "SELL")
