-- Candidate Event：市场异动发现结果（第一阶段·发现市场异动）
-- 与 strategy_lab.experiment_run / run_signal 分表：
--   前者记录"市场上发现了什么"（观测事实，无策略执行语义）；
--   后者记录"某策略如何执行历史实验"（回测产物）。
-- 设计要点：
--   - 不绑定 run_id：异动发现可独立运行，不被回测周期绑架。
--   - 带完整计算参数：feature_name/period/threshold/factor_set_id/indicator_build_id，可复现。
--   - PIT 可证：known_at_cutoff = 信号使用的数据截止时点；signal_date <= known_at_cutoff 必须成立（CHECK）。
--   - 行情来源可追溯：market_source_id + factor_set_id 指向 public.market_daily_bar / adjusted_bar。

CREATE TABLE IF NOT EXISTS strategy_lab.candidate_event (
    event_id            UUID PRIMARY KEY,
    symbol              TEXT NOT NULL,
    signal_date         DATE NOT NULL,
    asset_class         TEXT NOT NULL,

    -- 异动判定
    feature_name        TEXT NOT NULL,
    period              INTEGER NOT NULL,
    zscore_value        DOUBLE PRECISION NOT NULL,
    threshold           DOUBLE PRECISION NOT NULL,
    direction           TEXT NOT NULL CHECK (direction IN ('high','low')),

    -- 可复现：计算参数与数据版本
    factor_set_id       UUID,
    market_source_id    TEXT,
    indicator_build_id  TEXT,
    known_at_cutoff     DATE NOT NULL,

    -- 研究状态（与回测 status 解耦）
    status              TEXT NOT NULL DEFAULT 'candidate'
                        CHECK (status IN ('candidate','reviewing','confirmed','rejected')),
    notes               TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),

    CONSTRAINT candidate_event_grain UNIQUE
        (symbol, signal_date, feature_name, period, factor_set_id),
    -- PIT：事件只能用 T 日及之前的数据；known_at_cutoff 不得早于信号日
    CONSTRAINT candidate_event_pit CHECK (known_at_cutoff >= signal_date)
);

COMMENT ON TABLE strategy_lab.candidate_event IS
    '市场异动候选事件。独立于 backtest run；带计算参数与 PIT 截止时点，可复现可追溯。';
COMMENT ON COLUMN strategy_lab.candidate_event.known_at_cutoff IS
    '产生该信号时使用的数据截止日；signal_date <= known_at_cutoff（CHECK 保证 PIT）。';
COMMENT ON COLUMN strategy_lab.candidate_event.factor_set_id IS
    'HFQ 因子版本，指向 public.market_adjustment_factor_set；Raw 异动可为 NULL。';

CREATE INDEX IF NOT EXISTS idx_candidate_event_date
    ON strategy_lab.candidate_event(signal_date);
CREATE INDEX IF NOT EXISTS idx_candidate_event_symbol_date
    ON strategy_lab.candidate_event(symbol, signal_date);
CREATE INDEX IF NOT EXISTS idx_candidate_event_feature
    ON strategy_lab.candidate_event(feature_name, signal_date);
