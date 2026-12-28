-- strategy_lab Schema V0.1
-- 策略试验与结果归档
-- 职责：保存实验定义、参数版本、股票池、信号快照、订单成交、配对交易、净值与绩效
-- 不负责：重新计算行情指标、保存完整 OHLCV、覆盖历史运行结果

CREATE SCHEMA IF NOT EXISTS strategy_lab;

-- ============================================
-- 1. 实验与参数配置
-- ============================================

CREATE TABLE strategy_lab.experiment (
    experiment_id UUID PRIMARY KEY,
    experiment_key TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    hypothesis TEXT NOT NULL,
    description TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE strategy_lab.experiment_variant (
    variant_id UUID PRIMARY KEY,
    experiment_id UUID NOT NULL
        REFERENCES strategy_lab.experiment(experiment_id)
        ON DELETE RESTRICT,

    variant_key TEXT NOT NULL,
    config_version INTEGER NOT NULL DEFAULT 1,

    -- 完整策略配置：周期、阈值、组合条件、退出规则等
    config JSONB NOT NULL,

    -- 对规范化 JSON 配置计算 SHA-256
    config_sha256 CHAR(64) NOT NULL,

    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),

    UNIQUE (experiment_id, variant_key),
    UNIQUE (experiment_id, config_sha256)
);

-- ============================================
-- 2. 股票池
-- ============================================

CREATE TABLE strategy_lab.universe_snapshot (
    universe_id UUID PRIMARY KEY,

    name TEXT NOT NULL,

    start_date DATE NOT NULL,
    end_date DATE NOT NULL,
    warmup_start_date DATE NOT NULL,

    -- full_market / explicit_list
    universe_mode TEXT NOT NULL,

    -- 历史股票池规则
    universe_rule JSONB NOT NULL,

    universe_sha256 CHAR(64) NOT NULL,

    member_count INTEGER NOT NULL DEFAULT 0,

    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),

    CHECK (warmup_start_date <= start_date),
    CHECK (start_date <= end_date),

    UNIQUE (universe_sha256)
);

CREATE TABLE strategy_lab.universe_member (
    universe_id UUID NOT NULL
        REFERENCES strategy_lab.universe_snapshot(universe_id)
        ON DELETE RESTRICT,

    exchange CHAR(2) NOT NULL,
    canonical_id CHAR(6) NOT NULL,

    list_date DATE,
    delist_date DATE,

    asset_class TEXT NOT NULL DEFAULT 'stock',

    PRIMARY KEY (universe_id, exchange, canonical_id)
);

-- ============================================
-- 3. 每一次实际运行
-- ============================================

CREATE TABLE strategy_lab.experiment_run (
    run_id UUID PRIMARY KEY,

    variant_id UUID NOT NULL
        REFERENCES strategy_lab.experiment_variant(variant_id)
        ON DELETE RESTRICT,

    universe_id UUID NOT NULL
        REFERENCES strategy_lab.universe_snapshot(universe_id)
        ON DELETE RESTRICT,

    -- queued / running / succeeded / failed / cancelled
    status TEXT NOT NULL,

    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,

    -- 四个仓库的实际代码版本
    strategy_commit TEXT,
    indicators_commit TEXT,
    base_commit TEXT,
    backtest_commit TEXT,

    -- 数据来源及版本快照信息
    input_manifest JSONB NOT NULL DEFAULT '{}',

    -- 成交方式、费用模型、T+1 等执行假设
    execution_policy JSONB NOT NULL DEFAULT '{}',

    error_message TEXT,

    CHECK (
        status IN ('queued', 'running', 'succeeded',
                   'failed', 'cancelled')
    )
);

CREATE INDEX idx_experiment_run_variant
    ON strategy_lab.experiment_run(variant_id, started_at DESC);

CREATE INDEX idx_experiment_run_status
    ON strategy_lab.experiment_run(status, started_at DESC);

-- ============================================
-- 4. 信号历史
-- ============================================

CREATE TABLE strategy_lab.run_signal (
    signal_id UUID PRIMARY KEY,

    run_id UUID NOT NULL
        REFERENCES strategy_lab.experiment_run(run_id)
        ON DELETE RESTRICT,

    exchange CHAR(2) NOT NULL,
    canonical_id CHAR(6) NOT NULL,

    signal_date DATE NOT NULL,
    signal_type TEXT NOT NULL,

    -- emitted / selected / filtered
    decision_status TEXT NOT NULL,

    -- 价格、成交量不同周期的 Z-Score
    feature_values JSONB NOT NULL,

    -- 本次决策使用的阈值和规则
    rule_values JSONB NOT NULL,

    reason_codes TEXT[] NOT NULL DEFAULT '{}',

    target_weight NUMERIC(12,8),

    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),

    UNIQUE (
        run_id, exchange, canonical_id,
        signal_date, signal_type
    ),

    UNIQUE (run_id, signal_id)
);

CREATE INDEX idx_run_signal_security_date
    ON strategy_lab.run_signal(
        run_id, exchange, canonical_id, signal_date
    );

-- ============================================
-- 5. 订单与成交
-- ============================================

CREATE TABLE strategy_lab.run_order (
    order_id UUID PRIMARY KEY,

    run_id UUID NOT NULL
        REFERENCES strategy_lab.experiment_run(run_id)
        ON DELETE RESTRICT,

    signal_id UUID,

    exchange CHAR(2) NOT NULL,
    canonical_id CHAR(6) NOT NULL,

    decision_date DATE NOT NULL,
    order_date DATE NOT NULL,

    side TEXT NOT NULL,
    requested_qty BIGINT NOT NULL,
    filled_qty BIGINT NOT NULL DEFAULT 0,

    status TEXT NOT NULL,
    reject_reason TEXT,

    UNIQUE (run_id, order_id),

    FOREIGN KEY (run_id, signal_id)
        REFERENCES strategy_lab.run_signal(run_id, signal_id)
        ON DELETE RESTRICT,

    CHECK (side IN ('BUY', 'SELL')),
    CHECK (requested_qty >= 0),
    CHECK (filled_qty >= 0)
);

CREATE TABLE strategy_lab.run_fill (
    fill_id UUID PRIMARY KEY,

    run_id UUID NOT NULL,
    order_id UUID NOT NULL,

    fill_date DATE NOT NULL,
    filled_qty BIGINT NOT NULL,
    fill_price NUMERIC(20,8) NOT NULL,

    commission NUMERIC(20,8) NOT NULL DEFAULT 0,
    stamp_duty NUMERIC(20,8) NOT NULL DEFAULT 0,
    transfer_fee NUMERIC(20,8) NOT NULL DEFAULT 0,
    slippage_cost NUMERIC(20,8) NOT NULL DEFAULT 0,

    UNIQUE (run_id, fill_id),

    FOREIGN KEY (run_id, order_id)
        REFERENCES strategy_lab.run_order(run_id, order_id)
        ON DELETE RESTRICT,

    CHECK (filled_qty > 0),
    CHECK (fill_price > 0)
);

CREATE INDEX idx_run_fill_order
    ON strategy_lab.run_fill(order_id, fill_date);

-- ============================================
-- 6. 配对交易历史
-- ============================================

CREATE TABLE strategy_lab.run_trade (
    trade_id UUID PRIMARY KEY,

    run_id UUID NOT NULL
        REFERENCES strategy_lab.experiment_run(run_id)
        ON DELETE RESTRICT,

    exchange CHAR(2) NOT NULL,
    canonical_id CHAR(6) NOT NULL,

    -- initial signal
    initial_signal_id UUID,

    opened_date DATE NOT NULL,
    closed_date DATE,

    status TEXT NOT NULL,

    entry_qty BIGINT NOT NULL,
    exit_qty BIGINT NOT NULL DEFAULT 0,

    avg_entry_price NUMERIC(20,8),
    avg_exit_price NUMERIC(20,8),

    gross_pnl NUMERIC(20,8),
    net_pnl NUMERIC(20,8),

    gross_return NUMERIC(16,10),
    net_return NUMERIC(16,10),

    total_cost NUMERIC(20,8),

    holding_days INTEGER,
    exit_reason TEXT,

    UNIQUE (run_id, trade_id),

    FOREIGN KEY (run_id, initial_signal_id)
        REFERENCES strategy_lab.run_signal(run_id, signal_id)
        ON DELETE RESTRICT,

    CHECK (status IN ('OPEN', 'CLOSED', 'UNRESOLVED'))
);

CREATE INDEX idx_run_trade_security
    ON strategy_lab.run_trade(
        run_id, exchange, canonical_id, opened_date
    );

CREATE INDEX idx_run_trade_return
    ON strategy_lab.run_trade(run_id, net_return);

-- Trade-Fill 关联表：支持分批买卖
CREATE TABLE strategy_lab.run_trade_fill (
    run_id UUID NOT NULL,
    trade_id UUID NOT NULL,
    fill_id UUID NOT NULL,

    allocation_role TEXT NOT NULL,
    allocated_qty BIGINT NOT NULL,

    PRIMARY KEY (
        run_id, trade_id, fill_id, allocation_role
    ),

    FOREIGN KEY (run_id, trade_id)
        REFERENCES strategy_lab.run_trade(run_id, trade_id)
        ON DELETE RESTRICT,

    FOREIGN KEY (run_id, fill_id)
        REFERENCES strategy_lab.run_fill(run_id, fill_id)
        ON DELETE RESTRICT,

    CHECK (allocation_role IN ('ENTRY', 'EXIT')),
    CHECK (allocated_qty > 0)
);

-- ============================================
-- 7. 每日净值与绩效
-- ============================================

CREATE TABLE strategy_lab.run_equity_point (
    run_id UUID NOT NULL
        REFERENCES strategy_lab.experiment_run(run_id)
        ON DELETE RESTRICT,

    date DATE NOT NULL,

    cash NUMERIC(20,8) NOT NULL,
    market_value NUMERIC(20,8) NOT NULL,
    total_asset NUMERIC(20,8) NOT NULL,

    nav NUMERIC(20,10) NOT NULL,
    cumulative_return NUMERIC(16,10) NOT NULL,

    PRIMARY KEY (run_id, date)
);

CREATE TABLE strategy_lab.run_summary (
    run_id UUID PRIMARY KEY
        REFERENCES strategy_lab.experiment_run(run_id)
        ON DELETE RESTRICT,

    total_return DOUBLE PRECISION,
    annual_return DOUBLE PRECISION,
    sharpe DOUBLE PRECISION,
    max_drawdown DOUBLE PRECISION,
    calmar DOUBLE PRECISION,
    win_rate DOUBLE PRECISION,

    n_signals INTEGER NOT NULL DEFAULT 0,
    n_orders INTEGER NOT NULL DEFAULT 0,
    n_fills INTEGER NOT NULL DEFAULT 0,
    n_trades INTEGER NOT NULL DEFAULT 0,

    avg_holding_days DOUBLE PRECISION,

    -- 扩展统计指标
    metrics_extra JSONB NOT NULL DEFAULT '{}',

    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ============================================
-- 数据规则
-- ============================================
-- 1. Run 永远不覆盖：相同参数再次执行也生成新 run_id
-- 2. 运行完成后，实验输入和结果不可修改
-- 3. 不复制 Base 和 Indicators 的全部行情数据
