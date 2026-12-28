"""B1 convergence: run a Signal Dataset through the ONE canonical execution kernel.

Why this module exists
----------------------
``historical_runtime.executor`` / ``historical_runtime.ledger`` implement a
deliberately minimal P0 execution model (fixed 100 shares, zero fees, no T+1,
no price limits). ``execution.engine`` / ``execution.kernel`` implement the
canonical A-share execution semantics shared by the daily and intraday drivers
(lot rounding, cash constraint, T+1 lots, limit-up/limit-down, ST policy,
suspension states, costs, exit retries, Order/Fill/Trade/Ledger/Equity events).

Two general execution implementations must not keep diverging. This module is
the *input adapter* that connects the Host's Signal Dataset consumption to the
canonical kernel. It adds no execution, cost, rule or accounting semantics of
its own:

    Signal Dataset + dual sealed clocks + explicit AllocationPolicy
        -> TargetPortfolio decisions (weights / explicit share targets / exits)
        -> execution.engine.run()  (canonical kernel, daily driver)
        -> BacktestResult event chain
        -> RunManifest / BacktestRun (Decimal projections)

What the Host keeps owning (unchanged, per matrix.md §4 and B0):
    - official trading calendar drives time;
    - HFQ clock is research input only, Raw clock funds fills and marking;
    - sealed provenance gate on both clocks (loader domain in production);
    - StrategyRun identity / content-hash Preflight;
    - Universe membership rejection;
    - five-field input fingerprints bound to each clock's seal.

Rule coverage note (honest capability statement): the daily Host path decides at
a day's close and executes on the next official day, and the kernel settles sells
before buys, so the T+1 lot gate cannot bind there — it is enforced by the same
``RuleSet`` and is covered by the kernel/intraday tests. The rules that *do* bind
on this path and are asserted by ``tests/historical_runtime/test_kernel_execution.py``
are: NO_MARKET_DATA (halt / missing Raw bar), ZERO_VOLUME, OPEN_LIMIT_UP,
OPEN_LIMIT_DOWN, ST policy, INSUFFICIENT_CASH, T_PLUS_1 partial-sell eligibility,
NO_NEXT_SESSION, and — only when configured — GAP_UP_TOO_HIGH /
GAP_REFERENCE_UNKNOWN (Raw open vs Raw pre_close, disclosed in the manifest as
``max_gap_up_pct`` / ``gap_basis``; absent when the rule is off).

Semantic-change disclosure (B1 (c)): results from this path are NOT comparable
to legacy fixed-lot zero-fee runs. The manifest records ``execution_engine``,
``execution_semantics`` (allocation, costs, rules, lot, fill policy) so a reader
can tell which semantics produced a number.

Precision boundary (G7.2): ``accounting.accounting.Portfolio`` keeps cash, cost
basis, lots, marks, ledger entries and equity/NAV in Decimal; planner target
sizing and cash affordability also use Decimal. The kernel's Bar/Fill/Trade
event models and the ``CostModel.breakdown`` fill calculation are still float,
so they are converted once with ``D`` when entering the ledger and quantized
with ``q6`` at persistence/output boundaries. G7.3/G7.4 must move the event
models themselves before this path claims the full §9.3 precision contract.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Protocol

from nooshare_core.backtest.accounting.costs import CostModel
from nooshare_core.backtest.accounting.money import D, q6
from nooshare_core.backtest.domain.corporate_actions import CorporateActionEvent
from nooshare_core.backtest.domain.models import (
    EXIT_STOP_LOSS,
    EXIT_STRATEGY,
    LIMIT_SOURCE_CONFLICT,
    LIMIT_SOURCE_DERIVED,
    LIMIT_SOURCE_MISSING,
    LIMIT_SOURCE_PIT,
    LIMIT_SOURCE_UNRESOLVED,
    BacktestResult,
    TargetPortfolio,
)
from nooshare_core.backtest.domain.models import Bar as KernelBar
from nooshare_core.backtest.domain.rules import (
    LimitRule,
    LimitRuleResolver,
    RuleSet,
    limit_prices_decimal,
)
from nooshare_core.backtest.execution.engine import ENGINE_VERSION, DecisionContext, EngineConfig
from nooshare_core.backtest.execution.engine import run as run_canonical_engine
from nooshare_core.backtest.execution.execution import ExecutionConfig
from nooshare_core.backtest.historical_runtime.clock import DailyClock, TradingCalendar
from nooshare_core.backtest.historical_runtime.corporate_actions import (
    corporate_action_disclosure,
    reference_price_on_ex_date_decimal,
)
from nooshare_core.backtest.historical_runtime.cross_section import CrossSectionContext
from nooshare_core.backtest.historical_runtime.evidence_bundle import build_run_evidence_bundle
from nooshare_core.backtest.historical_runtime.identity import (
    ListingIdentity,
    ListingIdentityResolver,
    SuspensionFactsResolver,
)
from nooshare_core.backtest.historical_runtime.limit_rules import (
    LIMIT_RULE_POLICIES,
    POLICY_DERIVED_AUTHORIZED,
    POLICY_STRICT,
    LimitRuleCoverage,
    LimitRuleFactsResolver,
)
from nooshare_core.backtest.historical_runtime.manifest import (
    InputEvidenceFingerprint,
    RunManifest,
)
from nooshare_core.backtest.historical_runtime.models import (
    BacktestRun,
    IntentType,
    PortfolioSnapshot,
    Position,
    PositionView,
    SignalAction,
    StrategyRunRef,
    TradeIntent,
)
from nooshare_core.backtest.historical_runtime.plugin import (
    ContractVersionError,
    PluginContractViolation,
    PortfolioAwarePlugin,
    check_contract_version,
)
from nooshare_core.backtest.historical_runtime.runner import (
    PreflightError,
    resolve_market_inputs,
    verify_dataset,
)
from nooshare_core.backtest.historical_runtime.signal_dataset import SignalDataset
from nooshare_core.backtest.historical_runtime.universe import Universe

EXECUTION_ENGINE = f"canonical-kernel-v{ENGINE_VERSION}"


def _yyyymmdd(day: date) -> int:
    return day.year * 10000 + day.month * 100 + day.day


def _from_yyyymmdd(value: int) -> date:
    return date(value // 10000, (value // 100) % 100, value % 100)


# ---------------------------------------------------------------------------
# Allocation: an explicit, disclosed path from Signal to position size
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AllocationContext:
    """Account facts available at the decision close (never the next open).

    Sizing uses only decision-time state, so it cannot look ahead into the
    execution bar. ``held_values`` are Raw marks of current positions.
    """

    total_asset: Decimal
    cash: Decimal
    held_shares: Mapping[str, int]
    held_values: Mapping[str, Decimal]


class AllocationPolicy(Protocol):
    """Explicit allocation path required by Portfolio Backtest.

    Portfolio Backtest must not default to equal weight or a hidden fixed
    fraction: a run without an allocation policy is rejected at Preflight.
    """

    @property
    def policy_id(self) -> str:
        """Stable identifier recorded in the RunManifest disclosure."""

    def params(self) -> dict[str, object]:
        """Serializable parameters recorded in the RunManifest."""

    def entry_targets(
        self, entries: Sequence[str], context: AllocationContext
    ) -> tuple[dict[str, float], dict[str, int]]:
        """Return ``(weights, target_shares)`` for ENTRY signals.

        Exactly one of the two mappings is populated per policy: weight-based
        policies express a fraction of equity, share-based policies express an
        absolute position target (no float weight round-trip).
        """


@dataclass(frozen=True)
class FixedSharesAllocation:
    """Add a fixed number of shares per ENTRY (A-share lot multiples).

    Reproduces the legacy P0 fixed-lot semantics exactly, which makes it the
    reference policy for differential tests against the legacy executor.
    """

    shares: int = 100
    lot: int = 100
    policy_id: str = "fixed_shares"

    def __post_init__(self) -> None:
        if isinstance(self.shares, bool) or not isinstance(self.shares, int):
            raise ValueError("shares must be an integer")
        if self.shares <= 0:
            raise ValueError("shares must be > 0")
        if self.lot > 0 and self.shares % self.lot != 0:
            raise ValueError(
                f"shares={self.shares} must be a multiple of lot={self.lot}"
            )

    def params(self) -> dict[str, object]:
        return {"shares": self.shares, "lot": self.lot}

    def entry_targets(
        self, entries: Sequence[str], context: AllocationContext
    ) -> tuple[dict[str, float], dict[str, int]]:
        targets = {
            lid: int(context.held_shares.get(lid, 0)) + self.shares for lid in entries
        }
        return {}, targets


@dataclass(frozen=True)
class FixedFractionAllocation:
    """Target a fixed fraction of decision-time equity per ENTRY."""

    fraction: Decimal
    policy_id: str = "fixed_fraction"

    def __post_init__(self) -> None:
        fraction = D(self.fraction)
        if fraction <= 0 or fraction > 1:
            raise ValueError("fraction must be in (0, 1]")
        object.__setattr__(self, "fraction", fraction)

    def params(self) -> dict[str, object]:
        return {"fraction": str(self.fraction)}

    def entry_targets(
        self, entries: Sequence[str], context: AllocationContext
    ) -> tuple[dict[str, float], dict[str, int]]:
        if not entries or context.total_asset <= 0:
            return {}, {}
        weights: dict[str, float] = {}
        for lid in entries:
            held = context.held_values.get(lid, Decimal("0"))
            target_value = held + context.total_asset * self.fraction
            ratio = target_value / context.total_asset
            weights[lid] = float(min(ratio, Decimal(1)))
        return weights, {}


@dataclass(frozen=True)
class EqualWeightAllocation:
    """Equal weight across the explicit target set published by the Strategy.

    The selection snapshot owns membership and rank; this policy names the
    Backtest-side allocation method recorded in the manifest. Sizing is done by
    the selection adapter, never by the Thesis.
    """

    policy_id: str = "equal_weight"

    def params(self) -> dict[str, object]:
        return {"method": "equal_weight"}

    def entry_targets(
        self, entries: Sequence[str], context: AllocationContext
    ) -> tuple[dict[str, float], dict[str, int]]:
        if not entries:
            return {}, {}
        weight = 1.0 / len(entries)
        return {listing_id: weight for listing_id in entries}, {}


@dataclass(frozen=True)
class FixedCashAllocation:
    """Target a fixed cash amount per ENTRY (fraction derived at decision time)."""

    amount: Decimal
    policy_id: str = "fixed_cash"

    def __post_init__(self) -> None:
        amount = D(self.amount)
        if amount <= 0:
            raise ValueError("amount must be > 0")
        object.__setattr__(self, "amount", amount)

    def params(self) -> dict[str, object]:
        return {"amount": str(self.amount)}

    def entry_targets(
        self, entries: Sequence[str], context: AllocationContext
    ) -> tuple[dict[str, float], dict[str, int]]:
        if not entries or context.total_asset <= 0:
            return {}, {}
        weights: dict[str, float] = {}
        for lid in entries:
            held = context.held_values.get(lid, Decimal("0"))
            ratio = (held + self.amount) / context.total_asset
            weights[lid] = float(min(ratio, Decimal(1)))
        return weights, {}


# ---------------------------------------------------------------------------
# Execution configuration
# ---------------------------------------------------------------------------


# ListingIdentity / ListingIdentityResolver live in identity.py so the market
# loader can implement the protocol without an import cycle through the runner.


@dataclass(frozen=True)
class KernelExecutionConfig:
    """Everything that decides execution semantics for one canonical run."""

    allocation: AllocationPolicy
    cost_model: CostModel = field(default_factory=CostModel)
    rules: RuleSet = field(default_factory=RuleSet)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    listing_identities: Mapping[str, ListingIdentity] = field(default_factory=dict)
    # Preferred over ``listing_identities`` when present: resolves the board and
    # the ST status per execution day from Marketdata facts.
    identity_resolver: ListingIdentityResolver | None = None
    # Price-limit PIT facts (``market.listing_price_limit``) and the policy for a
    # security-day with no covering interval. Strict by default: an unknown band
    # refuses the trade instead of inventing one from a board prefix.
    limit_facts: LimitRuleFactsResolver | None = None
    limit_rule_policy: str = POLICY_STRICT
    limit_resolver: LimitRuleResolver | None = None
    suspension_facts: SuspensionFactsResolver | None = None
    strategy_version: str = "signal-dataset"
    data_version: str = "historical-runtime"
    corporate_actions: tuple[CorporateActionEvent, ...] = ()
    # What happens to a position the frozen dataset never exits. There is no
    # implicit default: the Task resolves it explicitly (see
    # tasks.run_portfolio_backtest.resolve_exit_policy) and the manifest records
    # which policy produced the numbers.
    exit_policy: str = "signal-exits"

    def semantics(self) -> dict[str, object]:
        """Disclosure block recorded in the RunManifest (B1 (c))."""
        if self.identity_resolver is not None:
            identity_source = "marketdata_resolver"
        elif self.listing_identities:
            identity_source = "provided"
        else:
            identity_source = "unresolved_main_board_default"
        # Disabled gap rule must leave the rules block byte-identical to the
        # pre-rule manifest; the two extra keys are disclosed only when active.
        rules_block: dict[str, object] = {
            "enable_t_plus_1": self.rules.enable_t_plus_1,
            "enable_st_filter": self.rules.enable_st_filter,
        }
        if self.rules.max_gap_up_pct is not None:
            rules_block["max_gap_up_pct"] = self.rules.max_gap_up_pct
            rules_block["gap_basis"] = "raw_open_vs_raw_pre_close"
        return {
            "engine": EXECUTION_ENGINE,
            "allocation_policy": self.allocation.policy_id,
            "allocation_params": self.allocation.params(),
            "lot": self.execution.lot,
            "allow_fractional": self.execution.allow_fractional,
            "costs": {
                "commission_bp": self.cost_model.commission_bp,
                "stamp_bp": self.cost_model.stamp_bp,
                "slippage_bp": self.cost_model.slippage_bp,
                "transfer_bp": self.cost_model.transfer_bp,
            },
            "rules": rules_block,
            # 涨跌停规则披露。policy / check_point / facts_source 是配置事实；
            # source / ipo_no_limit_honored / coverage 由 run() 按**实际构建出的
            # 执行 Bar** 统计后回填——披露必须来自真正加载并使用的规则数据，
            # 不能由配置声明或代码意图推断。
            "limit_rules": {
                "policy": self.limit_rule_policy,
                "check_point": "open",
                "facts_source": (
                    "market.listing_price_limit"
                    if self.limit_facts is not None
                    else "unresolved"
                ),
                "source": "unavailable",
                "ipo_no_limit_honored": None,
                "coverage": {},
            },
            "price_convention": "hfq_research_raw_execution_raw_mark",
            "listing_identity_source": identity_source,
            "st_status_source": (
                "marketdata_risk_intervals"
                if self.identity_resolver is not None
                else "static_identity_flag"
            ),
            "corporate_actions": corporate_action_disclosure(self.corporate_actions),
            "suspension": {
                "source": (
                    "market.listing_trading_status"
                    if self.suspension_facts is not None
                    else "bar_absence_only"
                ),
                "suspended_security_days": 0,
            },
            "exit_policy": self.exit_policy,
        }


# ---------------------------------------------------------------------------
# Input adaptation: clocks -> kernel bars, dataset -> decisions
# ---------------------------------------------------------------------------


_DEFAULT_LIMIT_RESOLVER = LimitRuleResolver()


def summarize_limit_rules(
    bars_by_date: Mapping[int, Mapping[str, KernelBar]]
) -> LimitRuleCoverage:
    """Count limit-rule provenance over the bars a run actually executed on.

    Walks the built kernel bars rather than the loader's intent, so the manifest
    cannot claim coverage the run did not have. The IPO window is evaluated from
    each bar's own ``trading_days_since_list`` and board identity through
    ``LimitRuleResolver``'s window table, so the disclosure and the rule that
    produced it cannot drift apart.
    """
    coverage = LimitRuleCoverage()
    for day_map in bars_by_date.values():
        for bar in day_map.values():
            coverage.total_security_days += 1
            if bar.limit_rule_source == LIMIT_SOURCE_PIT:
                coverage.pit_table_security_days += 1
            elif bar.limit_rule_source == LIMIT_SOURCE_DERIVED:
                coverage.derived_security_days += 1
            elif bar.limit_rule_source == LIMIT_SOURCE_MISSING:
                coverage.missing_rule_security_days += 1
            elif bar.limit_rule_source == LIMIT_SOURCE_CONFLICT:
                coverage.conflicting_rule_security_days += 1
            else:
                coverage.unresolved_security_days += 1

            if (
                bar.pre_close is None
                and not bar.no_limit
                and bar.limit_rule_source in (LIMIT_SOURCE_PIT, LIMIT_SOURCE_DERIVED)
            ):
                # The band rule exists but its reference price does not. RuleSet
                # will refuse the trade as LIMIT_REFERENCE_UNKNOWN; count that
                # separately from "no rule fact".
                coverage.reference_price_unknown_security_days += 1

            if bar.no_limit:
                coverage.no_limit_security_days += 1

            # IPO 评价只针对「PIT 没有给出事实」的 security-day：有覆盖行时 PIT 就是
            # 权威，板块推导出的 IPO 窗口只是近似，不能拿它去判定 PIT 未被遵守。
            from_pit = bar.limit_rule_source == LIMIT_SOURCE_PIT
            if bar.trading_days_since_list is not None and not from_pit:
                stype = LimitRuleResolver.security_type(bar.exchange, bar.canonical_id)
                window = _DEFAULT_LIMIT_RESOLVER.IPO_NO_LIMIT_DAYS.get(stype, 1)
                if bar.trading_days_since_list <= window:
                    coverage.ipo_window_security_days += 1
                    if bar.no_limit:
                        coverage.ipo_window_no_limit_days += 1
    return coverage


def _resolve_limit_band(
    *,
    listing_id: str,
    day: date,
    pre_close: Decimal | None,
    identity: ListingIdentity | None,
    is_st: bool,
    calendar: TradingCalendar,
    limit_facts: LimitRuleFactsResolver | None,
    limit_rule_policy: str,
    limit_resolver: LimitRuleResolver | None,
) -> dict[str, object]:
    """Resolve the execution day's price-limit band from PIT facts.

    Precedence, and why it is this order:

      1. a covering ``market.listing_price_limit`` interval is an explicit fact —
         ``applies=False`` means the exchange set NO band that day (a new
         listing's first days), ``applies=True`` prices the band from its ratio;
      2. more than one covering interval is a data defect: treated as UNKNOWN and
         counted, never resolved by picking a winner;
      3. no covering interval is UNKNOWN. Under the default strict policy that
         stays UNKNOWN and the gate refuses the trade; only a run that explicitly
         authorises ``derived_authorized`` gets a board-prefix approximation, and
         it is labelled ``derived`` so the manifest cannot overstate the evidence.

    ``limit_facts=None`` keeps the historical behaviour (the caller resolved
    nothing, so ``RuleSet`` derives as before) — used by callers that predate
    PIT loading, and labelled ``unresolved`` in the disclosure.
    """
    list_date = limit_facts.list_date_for(listing_id) if limit_facts is not None else None
    since_list: int | None = None
    if list_date is not None and day >= list_date:
        # 上市当日算第 1 个交易日，与 LimitRuleResolver.IPO_NO_LIMIT_DAYS 的口径一致。
        since_list = calendar.days_between_count(list_date, day) + 1

    resolved: dict[str, object] = {
        "limit_up_price": None,
        "limit_down_price": None,
        "no_limit": False,
        "limit_rule_source": LIMIT_SOURCE_UNRESOLVED,
        "list_date": _yyyymmdd(list_date) if list_date is not None else None,
        "trading_days_since_list": since_list,
    }
    if limit_facts is None:
        return resolved

    covering = limit_facts.covering_rules(listing_id, day)
    if len(covering) > 1:
        resolved["limit_rule_source"] = LIMIT_SOURCE_CONFLICT
        return resolved

    if len(covering) == 1:
        fact = covering[0]
        if not fact.applies:
            # 交易所当日不设涨跌幅限制：不能解释成 10%/20%/30%。
            resolved["limit_rule_source"] = LIMIT_SOURCE_PIT
            resolved["no_limit"] = True
            return resolved
        resolved["limit_rule_source"] = LIMIT_SOURCE_PIT
        ratio = fact.ratio
        if ratio is None:
            # 有覆盖行却没有比例：规则事实不完整，按 UNKNOWN 处理（不推导）。
            resolved["limit_rule_source"] = LIMIT_SOURCE_MISSING
            return resolved
        if pre_close is None:
            # 规则已知但参考价未知：保留 pit_table 来源、不给带宽，由 RuleSet 报
            # LIMIT_REFERENCE_UNKNOWN——与「缺规则事实」区分开，修复责任不同。
            return resolved
        lu, ld = limit_prices_decimal(
            pre_close, LimitRule(ratio=ratio, no_limit=False, source="pit_table")
        )
        resolved["limit_up_price"], resolved["limit_down_price"] = lu, ld
        return resolved

    if limit_rule_policy != POLICY_DERIVED_AUTHORIZED:
        resolved["limit_rule_source"] = LIMIT_SOURCE_MISSING
        return resolved

    resolver = limit_resolver if limit_resolver is not None else LimitRuleResolver()
    rule = resolver.resolve(
        exchange=identity.exchange if identity is not None else "",
        code=identity.symbol_code if identity is not None else "",
        is_st=is_st,
        exec_date=_yyyymmdd(day),
        trading_days_since_list=since_list,
    )
    resolved["limit_rule_source"] = LIMIT_SOURCE_DERIVED
    if rule.no_limit:
        resolved["no_limit"] = True
        return resolved
    if pre_close is None:
        # 同上：缺参考价不是缺规则，交由 RuleSet 报 LIMIT_REFERENCE_UNKNOWN。
        return resolved
    lu, ld = limit_prices_decimal(pre_close, rule)
    resolved["limit_up_price"], resolved["limit_down_price"] = lu, ld
    return resolved


def build_kernel_bars(
    execution_clock: DailyClock,
    days: Sequence[date],
    listing_ids: Sequence[str],
    identities: Mapping[str, ListingIdentity] | None = None,
    resolver: ListingIdentityResolver | None = None,
    limit_facts: LimitRuleFactsResolver | None = None,
    limit_rule_policy: str = POLICY_STRICT,
    limit_resolver: LimitRuleResolver | None = None,
    corporate_actions: Sequence[CorporateActionEvent] = (),
    suspension_facts: SuspensionFactsResolver | None = None,
) -> dict[int, dict[str, KernelBar]]:
    """Project the Raw execution clock onto canonical-kernel bars.

    Every official trading day is present, including days where no listing has
    a bar: time advances on the official calendar, and a halted listing simply
    has no bar, which the kernel reports as NO_MARKET_DATA instead of skipping
    the day or fabricating a price. ``pre_close`` is the previous available Raw
    close (a decision-time-known fact) so the limit resolver can price limits;
    ``mark_price`` is the Raw close (V0.7 X5-B), never HFQ.

    Exchange identity and ST status come from ``resolver`` (Marketdata facts,
    resolved per execution day) or from a static ``identities`` mapping. With
    neither, the bar carries no identity and the rule resolver falls back to its
    documented conservative behaviour — which the manifest discloses.

    Price-limit bands come from ``limit_facts`` (``market.listing_price_limit``
    PIT intervals) under ``limit_rule_policy``; each bar records which source
    produced its band so the run can disclose real coverage instead of intended
    coverage.
    """
    if limit_rule_policy not in LIMIT_RULE_POLICIES:
        raise ValueError(
            f"unknown limit_rule_policy {limit_rule_policy!r}; "
            f"expected one of {', '.join(LIMIT_RULE_POLICIES)}"
        )
    identities = identities or {}
    ex_date_events: dict[tuple[str, date], list[CorporateActionEvent]] = defaultdict(list)
    for event in corporate_actions:
        ex_date_events[(event.listing_id, event.ex_date)].append(event)

    bars_by_date: dict[int, dict[str, KernelBar]] = {}
    for day in days:
        day_map: dict[str, KernelBar] = {}
        for listing_id in listing_ids:
            bar = execution_clock.bar_store.get_bar(listing_id, day)
            if bar is None:
                continue
            identity = (
                resolver.identity_for(listing_id) if resolver is not None else None
            ) or identities.get(listing_id)
            is_st = (
                resolver.is_st_on(listing_id, day)
                if resolver is not None
                else bool(identity.is_st) if identity else False
            )
            history = execution_clock.bar_store.get_bars_as_of(listing_id, day)
            pre_close = history[-2].close if len(history) >= 2 else None
            day_events = ex_date_events.get((listing_id, day))
            if day_events and pre_close is not None:
                # The exchange's ex-date reference price replaces the previous
                # Raw close; None stays None so the band is UNKNOWN, not guessed.
                pre_close = reference_price_on_ex_date_decimal(pre_close, day_events)
            limits = _resolve_limit_band(
                listing_id=listing_id,
                day=day,
                pre_close=pre_close,
                identity=identity,
                is_st=is_st,
                calendar=execution_clock.calendar,
                limit_facts=limit_facts,
                limit_rule_policy=limit_rule_policy,
                limit_resolver=limit_resolver,
            )
            day_map[listing_id] = KernelBar(
                date=_yyyymmdd(day),
                symbol=listing_id,
                open=bar.open,
                high=bar.high,
                low=bar.low,
                close=bar.close,
                volume=None if bar.volume is None else int(bar.volume),
                mark_price=bar.close,
                pre_close=pre_close,
                canonical_id=identity.symbol_code if identity else "",
                exchange=identity.exchange if identity else "",
                is_st=is_st,
                is_suspended=(
                    suspension_facts.is_suspended_on(listing_id, day)
                    if suspension_facts is not None
                    else False
                ),
                limit_up_price=limits["limit_up_price"],  # type: ignore[arg-type]
                limit_down_price=limits["limit_down_price"],  # type: ignore[arg-type]
                no_limit=bool(limits["no_limit"]),
                list_date=limits["list_date"],  # type: ignore[arg-type]
                trading_days_since_list=limits["trading_days_since_list"],  # type: ignore[arg-type]
                limit_rule_source=str(limits["limit_rule_source"]),
            )
        bars_by_date[_yyyymmdd(day)] = day_map
    return bars_by_date


def _is_stop_loss_reason(reason: str | None) -> bool:
    """True when a strategy EXIT signal declares a stop loss.

    Strategy plugins publish free-form reasons (e.g.
    ``zscore_topn:stop_loss:pnl=-10.03%``). The Host only reads the declared
    STOP_LOSS token; it never re-evaluates a threshold or a PnL number.
    A normal top-N drop (``zscore_topn:dropped_from_target``) is deliberately
    not matched: it remains a TARGET_WEIGHT rebalance with no exit event.
    """
    return reason is not None and "stop_loss" in reason.lower()


@dataclass
class SignalDecisionAdapter:
    """Callable adapter: frozen Signals -> canonical-kernel TargetPortfolio decisions.

    Per-day mapping (decision close of day D, executed by the kernel on the next
    official day):
      ENTRY -> an explicit allocation target (weights or absolute shares);
      EXIT  -> ``exit_signals`` so the kernel tracks an ExitEvent and retries
               until flat (T+1 / limit / suspension rejections are retried, not
               silently dropped);
      HOLD  -> ``hold`` so an existing position is not rebalanced away;
      any other current position -> ``hold`` (signal-driven runs never rebalance
      a position the strategy did not mention).

    Two kinds of signal are NOT translated into decisions and are recorded
    instead, because a silently dropped signal is indistinguishable from a bug:
      * a signal for a listing outside the run universe (rejected by the runner);
      * an EXIT for a listing with no position — there is nothing to exit, so it
        is recorded in ``skipped_exits`` with reason ``exit_without_position``.

    Sizing uses only decision-close account state (cash, equity, held shares and
    their Raw marks), never the next day's bar, so allocation cannot look ahead.
    """

    dataset: SignalDataset
    day_by_key: dict[int, date]
    universe: Universe
    allocation: AllocationPolicy
    decision_version: str = "signal-dataset"
    skipped_exits: list[tuple[date, str]] = field(default_factory=list)

    def __call__(self, context: DecisionContext) -> TargetPortfolio | None:
        day = self.day_by_key.get(context.date)
        if day is None:
            return None
        signals = [s for s in self.dataset.signals_on(day) if s.listing_id in self.universe]
        if not signals:
            return None

        held_shares = {view.symbol: int(view.shares) for view in context.positions}
        held_values: dict[str, Decimal] = {}
        for view in context.positions:
            bar = context.bars.get(view.symbol)
            mark = D(bar.close) if bar is not None else D(view.avg_cost)
            held_values[view.symbol] = mark * Decimal(int(view.shares))

        entries: list[str] = []
        exits: dict[str, Decimal] = {}
        holds: set[str] = set()
        signal_ids: dict[str, str] = {}
        for signal in signals:
            listing_id = signal.listing_id
            signal_ids[listing_id] = signal.content_hash()
            if signal.action == SignalAction.ENTRY:
                entries.append(listing_id)
            elif signal.action == SignalAction.EXIT:
                if held_shares.get(listing_id, 0) <= 0:
                    self.skipped_exits.append((day, listing_id))
                    continue
                bar = context.bars.get(listing_id)
                exits[listing_id] = D(bar.close) if bar is not None else Decimal("0")
            else:
                holds.add(listing_id)

        allocation_context = AllocationContext(
            total_asset=D(context.total_asset),
            cash=D(context.cash),
            held_shares=held_shares,
            held_values=held_values,
        )
        weights, target_shares = self.allocation.entry_targets(entries, allocation_context)

        # Entries whose target equals the current position produce no order; they
        # must still be excluded from the implicit "hold" set below.
        mentioned = set(weights) | set(target_shares) | set(exits)
        hold = frozenset((set(held_shares) | holds) - mentioned)

        if not weights and not target_shares and not exits:
            return None  # HOLD-only day: no orders, positions explicitly held

        exit_signals = {
            listing_id: (EXIT_STRATEGY, reference, Decimal("0"), Decimal("0"), "gap")
            for listing_id, reference in exits.items()
        }
        return TargetPortfolio(
            decision_date=context.date,
            weights=weights,
            version=self.decision_version,
            signal_ids=signal_ids,
            hold=hold,
            exit_signals=exit_signals,
            target_shares=target_shares,
        )


@dataclass
class SelectionDecisionAdapter:
    """Daily Top-N target set -> equal-weight TargetPortfolio decisions.

    The selection snapshot is the authority for the target set. A decision day
    with no selected listing is an explicit liquidation target, not a missing
    signal. ENTRY/EXIT rows are audit events; they are not re-scanned to infer
    the target.
    """

    dataset: SignalDataset
    day_by_key: dict[int, date]
    universe: Universe
    decision_version: str = "selection-snapshot"
    skipped_exits: list[tuple[date, str]] = field(default_factory=list)

    def __call__(self, context: DecisionContext) -> TargetPortfolio | None:
        day = self.day_by_key.get(context.date)
        if day is None or not self.dataset.is_decision_day(day):
            return None
        selected = [
            row.listing_id
            for row in self.dataset.selection_on(day)
            if row.listing_id in self.universe
        ]
        weights: dict[str, float] = {}
        if selected:
            weight = 1.0 / len(selected)
            weights = {listing_id: weight for listing_id in selected}
        signals = [
            signal
            for signal in self.dataset.signals_on(day)
            if signal.listing_id in self.universe
        ]
        signal_ids = {
            signal.listing_id: signal.content_hash() for signal in signals
        }
        # A strategy EXIT that declares a stop loss is an audit event, not a
        # plain top-N rebalance. Carry it into the kernel as an explicit exit
        # intent so ExitEvent / Order / Trade keep the STOP_LOSS reason instead
        # of falling through to the generic TARGET_WEIGHT sell.
        held_shares = {
            view.symbol: int(view.shares) for view in context.positions
        }
        exit_signals: dict[str, tuple[str, Decimal, Decimal, Decimal, str]] = {}
        for signal in signals:
            if signal.action != SignalAction.EXIT:
                continue
            if not _is_stop_loss_reason(signal.reason):
                continue
            listing_id = signal.listing_id
            if held_shares.get(listing_id, 0) <= 0:
                continue
            bar = context.bars.get(listing_id)
            reference = D(bar.close) if bar is not None else Decimal("0")
            exit_signals[listing_id] = (
                EXIT_STOP_LOSS, reference, Decimal("0"), Decimal("0"), "gap"
            )
        return TargetPortfolio(
            decision_date=context.date,
            weights=weights,
            version=self.decision_version,
            signal_ids=signal_ids,
            hold=frozenset(),
            exit_signals=exit_signals,
        )


def build_selection_decision_callback(
    dataset: SignalDataset,
    days: Sequence[date],
    universe: Universe,
    *,
    decision_version: str = "selection-snapshot",
) -> SelectionDecisionAdapter:
    return SelectionDecisionAdapter(
        dataset=dataset,
        day_by_key={_yyyymmdd(day): day for day in days},
        universe=universe,
        decision_version=decision_version,
    )


def build_signal_decision_callback(
    dataset: SignalDataset,
    days: Sequence[date],
    universe: Universe,
    allocation: AllocationPolicy,
    *,
    decision_version: str = "signal-dataset",
) -> SignalDecisionAdapter:
    """Build the callable Signal -> TargetPortfolio adapter for one run."""
    return SignalDecisionAdapter(
        dataset=dataset,
        day_by_key={_yyyymmdd(day): day for day in days},
        universe=universe,
        allocation=allocation,
        decision_version=decision_version,
    )

@dataclass
class IntentRecord:
    """One TradeIntent as the Host received and resolved it (audit evidence).

    ``outcome`` is one of: ``exit`` (carried to the kernel as an exit intent),
    ``hold`` (position excluded from rebalancing), ``exit_without_position``
    (nothing to exit; recorded, not executed), ``hold_without_position``
    (nothing to hold; recorded), ``listing_not_in_universe`` (rejected),
    ``exit_overrides_entry`` (the frozen dataset re-entered the listing the
    same day; the position-aware EXIT wins and the conflict is disclosed).
    """

    decision_date: date
    listing_id: str
    intent_type: str
    reason: str | None
    outcome: str

    def to_dict(self) -> dict[str, object]:
        return {
            "decision_date": self.decision_date.isoformat(),
            "listing_id": self.listing_id,
            "intent_type": self.intent_type,
            "reason": self.reason,
            "outcome": self.outcome,
        }


@dataclass
class PluginDecisionAdapter:
    """Callable adapter: frozen Signal Dataset + ``manage_positions`` -> TargetPortfolio.

    Composition rule (backtest-implementation.md §2 / §7.4): the Portfolio
    Backtest *consumes the frozen entry Signals* and, inside the life of a real
    simulated position, calls the **same** Plugin's ``manage_positions`` for
    account-dependent EXIT / HOLD intents. So the adapter never replaces the
    Signal Dataset path — it layers the Plugin on top of it:

      ENTRY        only from the frozen Signal Dataset (``base`` adapter). The
                   Plugin cannot open a position; ``manage_positions`` has no
                   ENTRY intent by contract.
      EXIT         from the dataset's EXIT signals (``base``) OR from the
                   Plugin's EXIT intents. For the same listing the Plugin's
                   reason wins (it is the position-aware authority).
      HOLD         the Plugin's HOLD intent keeps an existing position out of
                   the implicit rebalance set, like a dataset HOLD signal.
      conflict     a Plugin EXIT on a listing the dataset re-enters the same
                   day: the EXIT wins and is recorded as
                   ``exit_overrides_entry`` — never silently dropped.

    Every intent is accounted for in ``intents``; none disappears.

    Honest context: the Plugin's ``DecisionContext`` is a real
    ``CrossSectionContext`` over the sealed **research** (HFQ) clock, so bar
    history, ``next_trading_day`` and ``trading_days_since`` come from the real
    calendar and bar store — nothing is stubbed. The ``PortfolioSnapshot`` is
    a frozen copy of the kernel's decision-close account state on the Raw
    ledger basis (average cost, first entry, T+1 sellable quantity).

    CRITICAL: the Plugin returns TradeIntents, NOT Orders. Anything else is a
    ``PluginContractViolation`` and stops the run.
    """

    plugin: PortfolioAwarePlugin
    base: SignalDecisionAdapter | SelectionDecisionAdapter
    backtest_run_id: str
    day_by_key: dict[int, date]
    universe: Universe
    research_clock: DailyClock
    decision_version: str = "signal-dataset+manage_positions"
    intents: list[IntentRecord] = field(default_factory=list)

    def __call__(self, context: DecisionContext) -> TargetPortfolio | None:
        day = self.day_by_key.get(context.date)
        if day is None:
            return None

        plugin_context = CrossSectionContext(
            as_of_date=day,
            universe=self.universe,
            _bar_store=self.research_clock.bar_store,
            calendar=self.research_clock.calendar,
        )
        snapshot = self._snapshot(day, context)
        raw_intents = self.plugin.manage_positions(plugin_context, snapshot)
        exits, holds = self._resolve_intents(day, context, raw_intents)

        target = self.base(context)
        weights = dict(target.weights) if target is not None else {}
        target_shares = dict(target.target_shares) if target is not None else {}
        exit_signals = dict(target.exit_signals) if target is not None else {}
        signal_ids = dict(target.signal_ids) if target is not None else {}
        base_hold = set(target.hold) if target is not None else set()

        # A Plugin EXIT overrides a same-day dataset re-entry of that listing.
        for listing_id in exits:
            if weights.pop(listing_id, None) is not None or target_shares.pop(
                listing_id, None
            ) is not None:
                self._mark(listing_id, "exit_overrides_entry")
        exit_signals.update(exits)

        mentioned = set(weights) | set(target_shares) | set(exit_signals)
        held = {view.symbol for view in context.positions if int(view.shares) > 0}
        hold = frozenset((base_hold | holds | held) - mentioned)

        if not weights and not target_shares and not exit_signals and not hold:
            return None
        return TargetPortfolio(
            decision_date=context.date,
            weights=weights,
            version=self.decision_version,
            signal_ids=signal_ids,
            hold=hold,
            exit_signals=exit_signals,
            target_shares=target_shares,
        )

    # -- account view ---------------------------------------------------------

    def _snapshot(self, day: date, context: DecisionContext) -> PortfolioSnapshot:
        """Frozen copy of the kernel's decision-close account state."""
        positions: dict[str, PositionView] = {}
        for view in context.positions:
            if int(view.shares) <= 0:
                continue
            bar = context.bars.get(view.symbol)
            positions[view.symbol] = PositionView(
                listing_id=view.symbol,
                quantity=int(view.shares),
                average_cost=D(view.avg_cost),
                first_entry_price=D(view.first_entry_price),
                first_entry_date=(
                    _from_yyyymmdd(int(view.first_entry_date))
                    if int(view.first_entry_date) > 0
                    else None
                ),
                sellable_shares=int(view.sellable_shares),
                trade_id=str(view.trade_id or ""),
                mark_price=D(bar.close) if bar is not None else None,
            )
        return PortfolioSnapshot(
            backtest_run_id=self.backtest_run_id,
            snapshot_date=day,
            cash=D(context.cash),
            positions=positions,
        )

    # -- intent resolution ----------------------------------------------------

    def _mark(self, listing_id: str, outcome: str) -> None:
        for record in reversed(self.intents):
            if record.listing_id == listing_id:
                record.outcome = outcome
                return

    def _resolve_intents(
        self,
        day: date,
        context: DecisionContext,
        raw_intents: Sequence[object],
    ) -> tuple[dict[str, tuple[str, Decimal, Decimal, Decimal, str]], set[str]]:
        """Validate and classify every returned intent; carry exits/holds out."""
        plugin_id = self.plugin.plugin_id()
        held = {view.symbol for view in context.positions if int(view.shares) > 0}
        exits: dict[str, tuple[str, Decimal, Decimal, Decimal, str]] = {}
        holds: set[str] = set()
        for index, item in enumerate(raw_intents):
            if not isinstance(item, TradeIntent):
                raise PluginContractViolation(plugin_id, index, item)
            listing_id = item.listing_id
            if listing_id not in self.universe:
                self.intents.append(
                    IntentRecord(day, listing_id, item.intent_type.value, item.reason,
                                 "listing_not_in_universe")
                )
                continue
            if item.intent_type == IntentType.EXIT:
                if listing_id not in held:
                    self.intents.append(
                        IntentRecord(day, listing_id, "EXIT", item.reason,
                                     "exit_without_position")
                    )
                    continue
                bar = context.bars.get(listing_id)
                reference = D(bar.close) if bar is not None else Decimal("0")
                reason = item.reason or EXIT_STRATEGY
                exits[listing_id] = (reason, reference, Decimal("0"), Decimal("0"), "gap")
                self.intents.append(
                    IntentRecord(day, listing_id, "EXIT", item.reason, "exit")
                )
            elif item.intent_type == IntentType.HOLD:
                if listing_id not in held:
                    self.intents.append(
                        IntentRecord(day, listing_id, "HOLD", item.reason,
                                     "hold_without_position")
                    )
                    continue
                holds.add(listing_id)
                self.intents.append(
                    IntentRecord(day, listing_id, "HOLD", item.reason, "hold")
                )
            else:  # pragma: no cover - IntentType has exactly two members
                raise PluginContractViolation(plugin_id, index, item)
        return exits, holds

    @property
    def skipped_exits(self) -> list[tuple[date, str]]:
        """EXIT intents with no position — the same shape the base adapters use."""
        return [
            (record.decision_date, record.listing_id)
            for record in self.intents
            if record.outcome == "exit_without_position"
        ]

    @property
    def rejected_intents(self) -> list[tuple[str, str]]:
        return [
            (record.listing_id, record.outcome)
            for record in self.intents
            if record.outcome == "listing_not_in_universe"
        ]

    def intent_summary(self) -> dict[str, int]:
        """Counts per intent outcome for the manifest's semantics disclosure."""
        summary: dict[str, int] = {}
        for record in self.intents:
            key = f"{record.intent_type.lower()}_{record.outcome}"
            summary[key] = summary.get(key, 0) + 1
        return dict(sorted(summary.items()))


def build_plugin_decision_callback(
    plugin: PortfolioAwarePlugin,
    base: SignalDecisionAdapter | SelectionDecisionAdapter,
    backtest_run_id: str,
    days: Sequence[date],
    universe: Universe,
    research_clock: DailyClock,
    *,
    decision_version: str = "signal-dataset+manage_positions",
) -> PluginDecisionAdapter:
    """Build the callable Dataset + PortfolioAwarePlugin -> TargetPortfolio adapter."""
    return PluginDecisionAdapter(
        plugin=plugin,
        base=base,
        backtest_run_id=backtest_run_id,
        day_by_key={_yyyymmdd(day): day for day in days},
        universe=universe,
        research_clock=research_clock,
        decision_version=decision_version,
    )



# ---------------------------------------------------------------------------
# Canonical runner
# ---------------------------------------------------------------------------


@dataclass
class CanonicalPortfolioRunner:
    """Portfolio Backtest over a Universe, executed by the canonical kernel.

    Single-security runs are a Universe of one (``for_listing``). The public
    surface mirrors ``PortfolioBacktestRunner`` so callers switch by choosing a
    runner, not by rewriting their flow; ``result`` exposes the full canonical
    event chain (orders / fills / trades / ledger / equity / positions /
    deviations / exit events) for persistence and validation.
    """

    clock: DailyClock
    universe: Universe
    initial_cash: Decimal
    backtest_run_id: str
    config: KernelExecutionConfig
    # Label for the research session fingerprint only; evidence comes from seals.
    source_product: str = "market.daily_bar_hfq"
    raw_execution_clock: DailyClock | None = None
    result: BacktestResult | None = field(default=None, init=False)
    rejected_signals: list[tuple[str, str]] = field(default_factory=list, init=False)
    # Every TradeIntent the Plugin returned and how the Host resolved it
    # (empty for signal-only runs). Input evidence for the Evidence Bundle.
    intent_log: list[IntentRecord] = field(default_factory=list, init=False)

    @classmethod
    def for_listing(
        cls,
        clock: DailyClock,
        listing_id: str,
        initial_cash: Decimal,
        backtest_run_id: str,
        config: KernelExecutionConfig,
        raw_execution_clock: DailyClock | None = None,
    ) -> CanonicalPortfolioRunner:
        return cls(
            clock=clock,
            universe=Universe.of([listing_id]),
            initial_cash=initial_cash,
            backtest_run_id=backtest_run_id,
            config=config,
            raw_execution_clock=raw_execution_clock,
        )

    def _resolve_inputs(self) -> tuple[DailyClock, DailyClock]:
        """Production input gate; overridden only by test-only runners."""
        return resolve_market_inputs(self.clock, self.raw_execution_clock)

    def run(
        self,
        dataset: SignalDataset,
        start_date: date,
        end_date: date,
        strategy_run_ref: StrategyRunRef | None = None,
        plugin: PortfolioAwarePlugin | None = None,
        strategy_run_params: Mapping[str, object] | None = None,
    ) -> RunManifest:
        """Execute one run.

        ``plugin`` is optional. Without it the run is signal-only (the frozen
        dataset drives ENTRY / EXIT / HOLD) and is byte-identical to the
        pre-contract-v3 behaviour. With it the Plugin's ``manage_positions``
        is layered on top of the dataset decisions (see ``PluginDecisionAdapter``).
        The Plugin must be a loaded, verified artifact whose StrategyRun
        records a contract version that declares ``manage_positions``; the
        Preflight below refuses anything else instead of probing with getattr.

        Calling the plugin is an execution-path fact, so it is gated here too,
        not only in the Task: a plugin handed to a run whose exit policy is
        ``signal-exits`` or ``hold-to-end`` is a contract violation (those
        policies never call ``manage_positions``), and a ``manage_positions``
        run must record the ``strategy_run_params`` its factory was built with
        — they are a consumed input and part of the replay evidence.
        """
        if plugin is not None and self.config.exit_policy != "manage_positions":
            raise PreflightError(
                f"exit policy {self.config.exit_policy!r} never calls "
                "manage_positions; a plugin can only drive a "
                "'manage_positions' run"
            )
        if plugin is not None and strategy_run_params is None:
            raise PreflightError(
                "a manage_positions run must record the StrategyRun parameters "
                "its plugin factory was built with (strategy_run_params)"
            )
        ref = verify_dataset(dataset, strategy_run_ref)
        research, execution = self._resolve_inputs()
        days = research.calendar.days_between(start_date, end_date)
        if not days:
            raise PreflightError(
                f"no official trading day in [{start_date}, {end_date}]; "
                " refusing to run on an empty calendar"
            )

        # Universe membership is a Host rule, enforced before the kernel sees
        # anything: an out-of-universe signal is rejected, never executed.
        self.rejected_signals = [
            (s.listing_id, "listing_not_in_universe")
            for s in dataset.signals
            if start_date <= s.signal_date <= end_date and s.listing_id not in self.universe
        ]

        bars_by_date = build_kernel_bars(
            execution,
            days,
            self.universe.listing_ids,
            self.config.listing_identities,
            self.config.identity_resolver,
            limit_facts=self.config.limit_facts,
            limit_rule_policy=self.config.limit_rule_policy,
            limit_resolver=self.config.limit_resolver,
            corporate_actions=self.config.corporate_actions,
            suspension_facts=self.config.suspension_facts,
        )
        # 披露来自实际构建的执行 Bar：统计每个 security-day 的涨跌停规则来源。
        limit_coverage = summarize_limit_rules(bars_by_date)
        if dataset.decision_days:
            if not isinstance(self.config.allocation, EqualWeightAllocation):
                raise PreflightError(
                    "dataset publishes explicit selection snapshots; the "
                    "allocation must be EqualWeightAllocation, got "
                    f"{self.config.allocation.policy_id!r}"
                )
            adapter = build_selection_decision_callback(
                dataset, days, self.universe
            )
            target_mode = "selection_snapshot"
        else:
            adapter = build_signal_decision_callback(
                dataset, days, self.universe, self.config.allocation
            )
            target_mode = "signal_events"
        plugin_disclosure: dict[str, object] | None = None
        if plugin is not None:
            # Contract v3 Preflight: the artifact must declare the member
            # (contract version on the StrategyRun) AND actually have it.
            # Either failure is a rejection, never a fallback.
            try:
                check_contract_version(ref.contract_version, require_portfolio_aware=True)
            except ContractVersionError as exc:
                raise PreflightError(
                    f"plugin {ref.plugin_id!r} cannot drive a portfolio-aware run: {exc}"
                ) from exc
            if not isinstance(plugin, PortfolioAwarePlugin):
                raise PreflightError(
                    f"plugin {ref.plugin_id!r} does not implement manage_positions; "
                    "a signal-only plugin cannot drive a portfolio-aware run"
                )
            adapter = build_plugin_decision_callback(
                plugin, adapter, self.backtest_run_id, days, self.universe, research
            )
            target_mode = f"{target_mode}+manage_positions"
            plugin_disclosure = {
                "plugin_id": plugin.plugin_id(),
                "plugin_version": plugin.plugin_version(),
                "contract_version": ref.contract_version,
                "plugin_artifact_hash": ref.plugin_artifact_hash,
                "strategy_repo_commit": ref.strategy_repo_commit,
            }
        engine_config = EngineConfig(
            initial_cash=self.initial_cash,
            run_id=self.backtest_run_id,
            strategy_version=self.config.strategy_version,
            data_version=self.config.data_version,
            cost_model=self.config.cost_model,
            rules=self.config.rules,
            execution=self.config.execution,
        )
        result = run_canonical_engine(
            bars_by_date,
            adapter,
            engine_config,
            corporate_actions=self.config.corporate_actions,
        )
        self.result = result

        for deviation in result.deviations:
            self.rejected_signals.append((deviation.symbol, deviation.reason))
        # An EXIT with no position is not an execution failure, but it must not
        # disappear either: record it so the run explains every consumed signal.
        self.rejected_signals.extend(
            (listing_id, "exit_without_position") for _, listing_id in adapter.skipped_exits
        )
        if isinstance(adapter, PluginDecisionAdapter):
            self.rejected_signals.extend(adapter.rejected_intents)
            assert plugin_disclosure is not None
            plugin_disclosure["intents"] = adapter.intent_summary()
            self.intent_log = list(adapter.intents)

        final_cash, final_equity, final_positions = self._final_state(result)
        execution_fp, research_fp = self._fingerprints(
            research, execution, start_date, end_date
        )
        fingerprints = [fp for fp in (execution_fp, research_fp) if fp is not None]

        semantics = dict(self.config.semantics())
        ca = dict(semantics["corporate_actions"])  # type: ignore[arg-type]
        ca["applied_cash_dividends"] = result.metadata.config.get(
            "corporate_action_dividends_applied", 0
        )
        semantics["corporate_actions"] = ca
        limits = dict(semantics["limit_rules"])  # type: ignore[arg-type]
        limits["source"] = limit_coverage.limit_rule_source
        limits["ipo_no_limit_honored"] = limit_coverage.ipo_no_limit_honored
        limits["coverage"] = limit_coverage.to_dict()
        semantics["limit_rules"] = limits
        semantics["decision_model"] = target_mode
        if plugin_disclosure is not None:
            semantics["plugin"] = plugin_disclosure
        suspension = dict(semantics["suspension"])  # type: ignore[arg-type]
        suspension["suspended_security_days"] = sum(
            1
            for day_map in bars_by_date.values()
            for bar in day_map.values()
            if bar.is_suspended
        )
        semantics["suspension"] = suspension

        # B4: freeze every input the kernel consumed and DERIVE the replay
        # level from what is actually embedded (a plugin-driven run stays
        # LIMITED until the Task attaches the verified artifact bytes).
        bundle = build_run_evidence_bundle(
            strategy_run_ref=ref,
            dataset=dataset,
            research_clock=research,
            execution_clock=execution,
            days=days,
            execution_bars_by_date=bars_by_date,
            execution_semantics=semantics,
            execution_engine=EXECUTION_ENGINE,
            start_date=start_date,
            end_date=end_date,
            universe_listings=list(self.universe.listing_ids),
            identity_facts=(
                self.config.identity_resolver
                if self.config.identity_resolver is not None
                else dict(self.config.listing_identities)
            ),
            limit_facts=self.config.limit_facts,
            suspension_facts=self.config.suspension_facts,
            corporate_actions=tuple(self.config.corporate_actions),
            intent_log=self.intent_log if plugin is not None else None,
            plugin_identity=plugin_disclosure,
            strategy_run_params=strategy_run_params if plugin is not None else None,
        )
        manifest = RunManifest(
            backtest_run_id=self.backtest_run_id,
            strategy_run_ref=ref,
            listing_id=(
                self.universe.listing_ids[0] if len(self.universe) == 1 else None
            ),
            start_date=start_date,
            end_date=end_date,
            initial_cash=Decimal(self.initial_cash),
            input_fingerprints=fingerprints,
            execution_fingerprint_ref=execution_fp,
            research_fingerprint_ref=research_fp,
            execution_provenance=execution.seal,
            research_provenance=research.seal if research is not execution else None,
            input_evidence_bundle=bundle.to_dict(),
            replayability=bundle.replayability(),
            universe_tag=self.universe.tag(),
            universe_size=len(self.universe),
            execution_engine=EXECUTION_ENGINE,
            execution_semantics=semantics,
            fill_policy=result.metadata.fill_policy,
        )
        manifest.finish(
            final_cash=final_cash,
            final_positions=final_positions,
            final_equity=final_equity,
            signal_count=dataset.row_count,
            order_count=len(result.orders),
            fill_count=len(result.fills),
            rejected_count=len(self.rejected_signals),
            trade_count=len(result.trades),
            exit_event_count=len(result.exit_events),
            deviation_count=len(result.deviations),
            equity_point_count=len(result.equity_curve),
            ledger_entry_count=len(result.ledger),
        )
        return manifest

    def build_backtest_run(self, manifest: RunManifest) -> BacktestRun:
        """The backtest_run identity record matching a finished manifest."""
        total_return: Decimal | None = None
        if manifest.final_equity is not None and manifest.initial_cash:
            total_return = q6(
                (manifest.final_equity - manifest.initial_cash) / manifest.initial_cash
            )
        return BacktestRun(
            backtest_run_id=manifest.backtest_run_id,
            strategy_run_ref=manifest.strategy_run_ref,
            initial_cash=manifest.initial_cash,
            start_date=manifest.start_date,
            end_date=manifest.end_date,
            final_cash=manifest.final_cash,
            final_equity=manifest.final_equity,
            total_return=total_return,
            signal_dataset_fingerprint=manifest.strategy_run_ref.content_hash,
        )

    # -- mapping ------------------------------------------------------------

    def _final_state(
        self, result: BacktestResult
    ) -> tuple[Decimal, Decimal, dict[str, Position]]:
        """Project canonical float results onto Decimal Host models.

        Cash and equity come from the kernel's own equity curve (already rounded
        to 6 decimals by ``Portfolio.mark``), so the projection adds no new
        rounding. Realized PnL per listing is summed from CLOSED trades, which
        the kernel derives from fills; nothing is recomputed here.
        """
        if not result.equity_curve:
            return q6(self.initial_cash), q6(self.initial_cash), {}
        last_point = result.equity_curve[-1]
        final_cash = q6(last_point.cash)
        final_equity = q6(last_point.total_asset)

        last_date = last_point.date
        realized: dict[str, Decimal] = {}
        for trade in result.trades:
            if trade.status == "CLOSED":
                realized[trade.symbol] = realized.get(
                    trade.symbol, Decimal("0")
                ) + D(trade.net_pnl)

        positions: dict[str, Position] = {}
        for snapshot in result.positions:
            if snapshot.date != last_date:
                continue
            if snapshot.shares <= 0:
                continue
            positions[snapshot.symbol] = Position(
                listing_id=snapshot.symbol,
                quantity=int(snapshot.shares),
                average_cost=q6(snapshot.avg_cost),
                realized_pnl=q6(realized.get(snapshot.symbol, Decimal("0"))),
            )
        return final_cash, final_equity, positions

    def _one_fingerprint(
        self, clock: DailyClock, start_date: date, end_date: date
    ) -> InputEvidenceFingerprint | None:
        from nooshare_core.backtest.historical_runtime.api import open_multi_session

        session = open_multi_session(
            clock, self.universe, start_date, end_date, self.source_product
        )
        try:
            return session.input_fingerprint()
        except ValueError:
            return None  # no market input in range: omitted, never fabricated

    def _fingerprints(
        self,
        research: DailyClock,
        execution: DailyClock,
        start_date: date,
        end_date: date,
    ) -> tuple[InputEvidenceFingerprint | None, InputEvidenceFingerprint | None]:
        execution_fp = self._one_fingerprint(execution, start_date, end_date)
        research_fp = (
            self._one_fingerprint(research, start_date, end_date)
            if research is not execution
            else None
        )
        return execution_fp, research_fp


__all__ = [
    "EXECUTION_ENGINE",
    "AllocationContext",
    "AllocationPolicy",
    "CanonicalPortfolioRunner",
    "IntentRecord",
    "EqualWeightAllocation",
    "FixedCashAllocation",
    "FixedFractionAllocation",
    "FixedSharesAllocation",
    "KernelExecutionConfig",
    "ListingIdentity",
    "ListingIdentityResolver",
    "PluginDecisionAdapter",
    "build_kernel_bars",
    "build_plugin_decision_callback",
    "build_signal_decision_callback",
    "summarize_limit_rules",
]
