"""G2 Phase 4 — Signal → DecisionEvent：PV-2/4 触发 → 目标组合。

信号源（任务书）：mtf-reconciliation/trigger_comparison.csv 中
rule == 'MTF-PV-2/4' 且 frozen_flag == True 的行（本次实测 74 行，
**不重算**——frozen_mtf.py 判定式已冻结，同 D 打包语义由 Phase 1 保证）。

available_at 语义（Phase 4 硬要求）：
- decision_timestamp = available_at = 触发时刻 D（分钟粒度，来自 CSV
  decision_at 列，如 '2024-01-02 13:05:00'）——不用日期或 Bar ID 替代；
- 内核 intraday 决策按 available_at 收取（intraday.py:412-423），在**下一
  执行时刻**（该标的下一根 Bar 的 interval_end）以 next-interval open 成交；
- DecisionEvent.__post_init__ 强制 available_at >= decision_timestamp，
  本构造二者相等。

三态语义区分（任务书硬要求，映射到 TargetPortfolio 契约）：
- **缺失 Decision**（该时刻无任何触发）→ 不生成 DecisionEvent（None）；
  引擎维持原 pending 状态/无操作，绝不重复执行旧目标；
- **空目标**（有决策但目标组合为空 = 清仓意图）→ 生成
  TargetPortfolio(weights={})——intraday 收取为「整份替换」，空 weights =
  清仓（intraday.py:413 注释：None=无新决策；空对象=清仓）；
- **零权重**（某标的显式权重 0 = 卖出该标的，其余保持）→ 该标的出现在
  weights 且值为 0.0，且**不在** hold 集合。未列出的持仓 = 目标权重 0
  （execution.py:101 注释），因此卖出语义须显式列出权重 0 或用退出通道；
  本模块的新建仓决策只列出新触发标的，历史持仓经 hold 显式保护，
  不被静默清仓。

signal 身份（可回溯）：
signal_id = g2:{rule}:{symbol}:{YYYYMMDD}T{HHMM}（params.signal_id 确定性
构造，规则写入 disclosure D-SIGNAL-ID）。StrategyLab run_signal.signal_date
是 date 类型无法承载分钟时点 → 本轮不改 schema、不写 DB；分钟身份完整
保留在 DecisionEvent.source_signal_ids 与 Run Artifact JSON。

权重口径（G2 冻结）：
- 同一决策时刻多个新触发 → 每标的 per_signal_weight（默认 0.10），总权重
  超上限时按 available_at/symbol 确定性排序截断（不引入随机）；
- 已持仓标的重复信号不加仓（units/decision.py:31 单仓语义）——本模块是
  无状态映射（trigger→target），持仓互斥由 driver 的 hold/weights 交集处理；
- ST 标的已在 universe 层剔除（Phase 6 裁决）。
"""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable

from nooshare_core.backtest.market_data.decision import DecisionEvent
from nooshare_core.backtest.market_data.marketdata import Precision
from nooshare_core.backtest.domain.models import TargetPortfolio

from .params import PV24_RULE, SOURCE_VERSION, TRIGGER_CSV, signal_id

TZ_SH = timezone(timedelta(hours=8))

__all__ = [
    "PvSignal",
    "SignalSet",
    "load_pv24_triggers",
    "decisions_from_triggers",
]


@dataclass(frozen=True)
class PvSignal:
    """一条 PV-2/4 触发观测（trigger_comparison.csv 行）。"""

    symbol: str
    date: int                 # YYYYMMDD
    decision_at: datetime     # Asia/Shanghai aware，分钟粒度
    rule: str                 # 'MTF-PV-2/4'
    n_volume_votes: int
    n_effective_tf: int
    id: str                   # g2:MTF-PV-2/4:{symbol}:{D}T{HHMM}

    @property
    def trading_date(self) -> int:
        return self.date


@dataclass
class SignalSet:
    signals: list[PvSignal] = field(default_factory=list)
    dropped_not_frozen: int = 0
    dropped_out_of_window: int = 0
    dropped_excluded_symbol: int = 0
    total_rows_of_rule: int = 0
    notes: list[str] = field(default_factory=list)


def _parse_dt(text: str) -> datetime:
    dt = datetime.strptime(text.strip(), "%Y-%m-%d %H:%M:%S")
    return dt.replace(tzinfo=TZ_SH)


def load_pv24_triggers(
    csv_path: str = TRIGGER_CSV,
    *,
    allowed_symbols: Iterable[str] | None = None,
    dates: Iterable[int] | None = None,
    rule: str = PV24_RULE,
) -> SignalSet:
    """从 trigger_comparison.csv 提取 PV-2/4 冻结触发（不重算）。

    过滤：
    - rule == PV24_RULE（实测 CSV 带 MTF- 前缀）
    - frozen_flag == True（True 74 行实测；False 行为未触发观测，不取）
    - allowed_symbols / dates 为 universe 收敛后的白名单
    """
    allow = set(allowed_symbols) if allowed_symbols is not None else None
    want_dates = set(dates) if dates is not None else None
    ss = SignalSet()
    with open(csv_path, newline="") as fh:
        for r in csv.DictReader(fh):
            if r["rule"] != rule:
                continue
            ss.total_rows_of_rule += 1
            if r["frozen_flag"] != "True":
                ss.dropped_not_frozen += 1
                continue
            sym = r["symbol"]
            if allow is not None and sym not in allow:
                ss.dropped_excluded_symbol += 1
                continue
            dt = _parse_dt(r["decision_at"])
            d = dt.year * 10000 + dt.month * 100 + dt.day
            if want_dates is not None and d not in want_dates:
                ss.dropped_out_of_window += 1
                continue
            ss.signals.append(PvSignal(
                symbol=sym, date=d, decision_at=dt, rule=rule,
                n_volume_votes=int(r["n_volume_votes_frozen"]),
                n_effective_tf=int(r["n_effective_tf_frozen"]),
                id=signal_id(rule, sym, dt),
            ))
    ss.signals.sort(key=lambda s: (s.decision_at, s.symbol, s.id))
    ss.notes.append(
        "信号源 = trigger_comparison.csv（Phase 1 冻结产物，sha 见 "
        "data_fingerprint.json），逐行读取，未重算任何判定式。"
    )
    return ss


def decisions_from_triggers(
    signals: Iterable[PvSignal],
    *,
    weight: float = 0.10,
    held_symbols_at_decision: dict[datetime, frozenset[str]] | None = None,
) -> list[DecisionEvent]:
    """触发按 available_at 分组 → DecisionEvent 序列。

    每个决策时刻生成一个 DecisionEvent：
    - weights: 新触发标的 → weight（确定性排序后）；
    - hold: 该时刻已持仓且**未被本批退出规则接管**的标的（防静默清仓）；
      调用方（driver/Phase 7）提供 held_symbols_at_decision 注入真实持仓；
      为 None 时 hold 为空——纯映射函数不知道持仓，Run 侧必须注入。
    - source_signal_ids: 该批全部 signal_id（可回溯身份链）。

    三态语义：
    - 无触发时刻不生成事件（缺失 Decision ≠ 空目标）；
    - 空目标清仓由调用方显式构造 TargetPortfolio(weights={})，本函数不产生；
    - 零权重卖出同样由调用方显式构造，本函数只生成建仓目标。
    """
    held = held_symbols_at_decision or {}
    grouped: dict[datetime, list[PvSignal]] = {}
    for s in signals:
        grouped.setdefault(s.decision_at, []).append(s)

    events: list[DecisionEvent] = []
    for ts in sorted(grouped):
        batch = sorted(grouped[ts], key=lambda s: (s.symbol, s.id))
        weights: dict[str, float] = {}
        sig_ids: dict[str, str] = {}
        for s in batch:
            if s.symbol in weights:
                continue  # 同标的同刻多信号 → 保留确定性首个（排序后）
            weights[s.symbol] = weight
            sig_ids[s.symbol] = s.id
        # 总权重截断：确定性排序（symbol 升序）逐个加入直到预算耗尽
        budget = 1.0
        final_w: dict[str, float] = {}
        for sym in sorted(weights):
            if budget < weight:
                break
            final_w[sym] = weight
            budget -= weight
        tp = TargetPortfolio(
            decision_date=ts.year * 10000 + ts.month * 100 + ts.day,
            weights=final_w,
            version=f"g2-pv24-{SOURCE_VERSION}",
            signal_ids=sig_ids,
            hold=held.get(ts, frozenset()),
        )
        did = "g2-decision-" + _stable_id(ts, sorted(final_w.items()))
        events.append(DecisionEvent(
            decision_id=did,
            decision_timestamp=ts,          # 真实分钟时点，非日期/Bar ID
            available_at=ts,                # = 决策时刻 D（冻结，无 lag）
            target_portfolio=tp,
            source_signal_ids=tuple(
                sig_ids[s] for s in sorted(final_w) if s in sig_ids
            ),
            decision_reason="MTF-PV-2/4 minute trigger",
            source_version=SOURCE_VERSION,
            source_id="g2-minute-adapter",
            timestamp_precision=Precision.SECOND,
        ))
    return events


def _stable_id(ts: datetime, pairs: list[tuple[str, float]]) -> str:
    import hashlib
    import json
    raw = json.dumps(
        {"ts": ts.isoformat(), "w": pairs}, sort_keys=True, ensure_ascii=False
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
