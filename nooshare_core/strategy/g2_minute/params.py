"""G2 Phase 4/6 冻结常量：路径、来源身份、期望分钟集、过滤规则。

本模块只定义常量与纯函数，不做 IO。所有数值来自本次实地核实（pro 实测）：

- minute_5d.csv sha256=fc85300966aa…（data_fingerprint.json 实测）
- daily_5d.csv factor_set_id=11111111-1111-4111-8111-111111111111
  在 market.daily_adjustment_factor 实测 adjustment_method='HFQ'
- trigger_comparison.csv 实测 rule 取值族带 MTF- 前缀（如 "MTF-PV-2/4"），
  与 signal-distributions/effective_tf_by_variant.csv 命名一致；
  MTF-PV-2/4 且 frozen_flag=True 实测 74 行。

Universe 实测：36 标的在 tong.symbol_meta 与 market.listing
均为 stock（含 sh688041 科创板）；symbol_meta 中 bj 前缀 stock 共 602 只，
但 G1 36 标的无 bj → 规则仍显式剔除 bj 前缀（北交所无日线参照链、
涨跌停规则不可核验）。
"""
from __future__ import annotations

# ---------------------------------------------------------------- runtime 资产
RUNTIME_ROOT = (
    "/home/travis/nooshare-workenv/repos/nooshare-backtest"
    "/.runtime/g2-first-minute"
)
MTF_DIR = f"{RUNTIME_ROOT}/mtf-reconciliation"
MINUTE_CSV = f"{MTF_DIR}/minute_44d_g2.csv"
DAILY_CSV = f"{MTF_DIR}/daily_44d_full.csv"
TRIGGER_CSV = f"{MTF_DIR}/trigger_comparison.csv"
# Run 产物目录（backtest 仓 gitignored；本轮只定义路径，由 Phase 7 写入）
RUN_ARTIFACT_DIR = f"{RUNTIME_ROOT}/run"

# ---------------------------------------------------------------- 数据源身份
SOURCE_TABLE = "market.intraday_bar"
SOURCE_ID = "market.intraday_bar@nooshare_dev"
# source_version 绑定导出 CSV 的 sha256 前缀，事件身份可溯源到该快照
SOURCE_VERSION = "minute44d-g2-6202e4f1"

DAILY_SOURCE_TABLE = "market.daily_bar JOIN market.daily_adjustment_factor"
DAILY_FACTOR_SET_ID = "11111111-1111-4111-8111-111111111111"
DAILY_FACTOR_STATUS = "validated"  # WP-12: market.daily_adjustment_factor 无版本维度，所有数据视为 validated

# ---------------------------------------------------------------- 窗口
DATES: tuple[int, ...] = (20240102, 20240103, 20240104, 20240105, 20240108)
PREV_TRADE_DATE = 20231229  # 窗口首日前一交易日（daily_5d.csv 实测存在，36/36）

# ---------------------------------------------------------------- 信号族
PV24_RULE = "MTF-PV-2/4"  # trigger_comparison.csv 实测 rule 值（带 MTF- 前缀）

# ---------------------------------------------------------------- 时段常量（minutes-of-day）
AM_OPEN = 9 * 60 + 30       # 570
AM_CLOSE = 11 * 60 + 30     # 690
PM_OPEN = 13 * 60           # 780
PM_CLOSE = 15 * 60          # 900
AUCTION_OPEN_MIN = 9 * 60 + 25   # 565 开盘集合竞价标签
CONTINUOUS_RANGES: tuple[tuple[int, int], ...] = (
    (AM_OPEN, AM_CLOSE), (PM_OPEN, PM_CLOSE),
)
# 竞价单点标签 → 升格为 [m, m+1) 区间（Phase 5 实测：契约拒绝零长区间），
# metadata 标 auction，见 disclosure D-AUCTION。
AUCTION_LABELS: dict[int, str] = {
    AUCTION_OPEN_MIN: "open",
    AM_CLOSE: "am_close",
    PM_CLOSE: "close",
}


def stock_expected_minutes() -> frozenset[int]:
    """stock 的期望分钟集 E 按任务书逐字定义（不含上卷豁免）。

    E_task = {09:25} ∪ [09:30,11:30) ∪ [13:00,14:57) ∪ {15:00}

    实测注记（data_fingerprint.json + 本次 CSV 复算）：标签 11:30:00 是
    **真实数据**（36/36 全有，AM 收市瞬间撮合，time-chain §2「edge 11:30:00
    15,434 行是真实交易所成交」），因此任务书 E_task 未列 11:30 属**遗漏**
    而非排除声明。本函数保留 E_task 逐字口径供审计对照；完整性判定实际
    使用 expected_stock_minute_mins() = E_task ∪ {11:30}（= E_impl），差异
    仅此一个标签，写入 disclosure D-TAIL。14:58/14:59 在两个口径下都**不在**
    期望集（尾桶豁免的实质）。
    """
    mins = set(range(AM_OPEN, AM_CLOSE))
    mins |= set(range(PM_OPEN, PM_CLOSE - 3))
    mins |= {AUCTION_OPEN_MIN, PM_CLOSE}
    return frozenset(mins)


def expected_stock_minute_mins() -> frozenset[int]:
    """stock 类期望分钟集（尾桶豁免后的权威定义，任务书冻结）。

    E = {09:25} ∪ [09:30,11:30) ∪ [13:00,14:57) ∪ {15:00}（任务书逐字定义）。

    14:57–15:00 是沪深主板收盘集合竞价时段（A 股微结构事实，非缺失）：
    stock 类在 14:58/14:59 恒无数据（data-auditor 全表实测：5,331 只正常
    股票同样缺失，机械按 240 连续桶检查会把它们全判缺桶）。含该时段的
    5m/15m/30m 上卷桶一律按 E∩桶区间 判 COMPLETE，不得标 PARTIAL。
    """
    mins = set(range(AM_OPEN, AM_CLOSE))          # 09:30..11:29
    mins |= set(range(PM_OPEN, PM_CLOSE - 3))     # 13:00..14:56（[13:00,14:57)）
    mins |= {AUCTION_OPEN_MIN, AM_CLOSE, PM_CLOSE}
    return frozenset(mins)


EXPECTED_STOCK_MINUTES_TASK = stock_expected_minutes()
EXPECTED_STOCK_MINUTES = expected_stock_minute_mins()


def minutes_of_day(hour: int, minute: int) -> int:
    return hour * 60 + minute


def is_continuous(minute_of_day: int) -> bool:
    return any(lo <= minute_of_day < hi for lo, hi in CONTINUOUS_RANGES)


def is_auction_label(minute_of_day: int) -> bool:
    return minute_of_day in AUCTION_LABELS


def classify_label(minute_of_day: int) -> str:
    """R1/R2/R3 分类（G2 冻结过滤规则，time-chain.md §2 + Amendment A-1）：

    regular       —— R2：[09:30,11:30) ∪ [13:00,15:00) 连续竞价桶，COMPLETE
    auction       —— R3：09:25 / 11:30 / 15:00 竞价单点桶 → [m,m+1) 区间
    tail_exempt   —— 14:58/14:59：stock 收盘集合竞价窗口，源恒无数据。
                     若数据中出现（扩样时可能发生）属期望集外 → 不生成事件，
                     计数留痕，不得据此把上卷桶标 PARTIAL（尾桶豁免义务）
    drop_lunch    —— R1：11:31..12:59 午休
    drop_pre      —— R1：time < 09:25 或 09:26..09:29（非制度内时点）
    drop_after    —— R1/A-1：time > 15:00 盘后固定价格段
                     （FILTERED_LEGAL_OUT_OF_SCOPE，计数进 Dataset Manifest）
    """
    if is_auction_label(minute_of_day):
        return "auction"
    if PM_CLOSE - 2 <= minute_of_day < PM_CLOSE:  # 14:58, 14:59
        # 收盘集合竞价窗口（14:57–15:00）内的标签：不在 stock 期望分钟集，
        # 若扩样时出现（实测全市场 ~8% 标的 14:58 有行）→ 不生成事件、计数留痕。
        # 14:57:00 保留（实测 36/36 全有，属连续竞价截止瞬间的真实成交桶）。
        return "tail_exempt"
    if is_continuous(minute_of_day):
        return "regular"
    if AM_CLOSE < minute_of_day < PM_OPEN:
        return "drop_lunch"
    if minute_of_day > PM_CLOSE:
        return "drop_after"
    return "drop_pre"                             # <09:25 与 09:26..09:29


def signal_id(rule: str, symbol: str, available_at) -> str:
    """确定性信号身份：g2:{rule}:{symbol}:{YYYYMMDD}T{HHMM}。

    strategy_lab.run_signal.signal_date 是 date 类型，无法承载分钟时点——
    本轮不改 schema、不写 DB；分钟信号身份完整保留在 Run Artifact/JSON
    （缺口写入 disclosure D-SIGNAL-ID）。
    """
    return (
        f"g2:{rule}:{symbol}:"
        f"{available_at.year:04d}{available_at.month:02d}{available_at.day:02d}"
        f"T{available_at.hour:02d}{available_at.minute:02d}"
    )


class AdapterError(ValueError):
    """适配器输入校验失败（raw4 不一致、非法 OHLC 等）。fail-closed。"""
