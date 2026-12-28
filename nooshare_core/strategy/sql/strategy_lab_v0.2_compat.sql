-- strategy_lab Schema V0.2 Compat — B+ 共存过渡迁移（用户拍板 2026-11-25）
--
-- 背景：数据库中已存在 T03 工作流创建并活跃使用的草稿表
--   （experiment / experiment_run / signal / trade，结构为 Z-Score 特化版），
--   与 v0.1 设计 DDL（sql/strategy_lab_v0.1.sql，12 张表）在
--   experiment / experiment_run 两表上表名相同、结构不同。
--
-- 本迁移（幂等，可重复执行）：
--   1. 给草稿 experiment / experiment_run 补齐 v0.1 的 run 元数据列（可空过渡，
--      不破坏 T03 现有读写）；
--   2. 创建 v0.1 中无表名冲突的 10 张表（variant / universe / run_signal /
--      run_order / run_fill / run_trade / run_trade_fill / run_equity_point /
--      run_summary），产物表 FK 挂到草稿 experiment_run(run_id) 主键上；
--   3. 新增 run_package 产物表（完整 RunPackage JSONB，超出 v0.1 设计，
--      供 nooshare 产品层一次加载完整 RunPackage）。
--
-- 未完成（后续独立任务）：草稿 signal/trade 数据向 run_signal/run_trade 的
-- 完整迁移、experiment/experiment_run 收敛到 v0.1 全结构、状态词汇统一
-- （草稿 pending/done vs v0.1 queued/running/succeeded/failed/cancelled）。
-- 迁移完成前，本文件与实际 schema 的差异以上方说明为准。

-- ============================================
-- 1. 草稿表补列（v0.1 元数据，可空过渡）
-- ============================================

ALTER TABLE strategy_lab.experiment
    ADD COLUMN IF NOT EXISTS hypothesis TEXT;

ALTER TABLE strategy_lab.experiment_run
    ADD COLUMN IF NOT EXISTS variant_id UUID,
    ADD COLUMN IF NOT EXISTS input_manifest JSONB NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS execution_policy JSONB NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS strategy_commit TEXT,
    ADD COLUMN IF NOT EXISTS indicators_commit TEXT,
    ADD COLUMN IF NOT EXISTS base_commit TEXT,
    ADD COLUMN IF NOT EXISTS backtest_commit TEXT;

-- ============================================
-- 2. 参数版本（v0.1 结构）
-- ============================================

CREATE TABLE IF NOT EXISTS strategy_lab.experiment_variant (
    variant_id UUID PRIMARY KEY,
    experiment_id UUID NOT NULL
        REFERENCES strategy_lab.experiment(experiment_id)
        ON DELETE RESTRICT,

    variant_key TEXT NOT NULL,
    config_version INTEGER NOT NULL DEFAULT 1,

    config JSONB NOT NULL,

    config_sha256 CHAR(64) NOT NULL,

    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),

    UNIQUE (experiment_id, variant_key),
    UNIQUE (experiment_id, config_sha256)
);

-- ============================================
-- 3. 股票池（v0.1 结构）
-- ============================================

CREATE TABLE IF NOT EXISTS strategy_lab.universe_snapshot (
    universe_id UUID PRIMARY KEY,

    name TEXT NOT NULL,

    start_date DATE NOT NULL,
    end_date DATE NOT NULL,
    warmup_start_date DATE NOT NULL,

    universe_mode TEXT NOT NULL,

    universe_rule JSONB NOT NULL,

    universe_sha256 CHAR(64) NOT NULL,

    member_count INTEGER NOT NULL DEFAULT 0,

    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),

    CHECK (warmup_start_date <= start_date),
    CHECK (start_date <= end_date),

    UNIQUE (universe_sha256)
);

CREATE TABLE IF NOT EXISTS strategy_lab.universe_member (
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
-- 4. 信号快照（v0.1 结构）
-- ============================================

CREATE TABLE IF NOT EXISTS strategy_lab.run_signal (
    signal_id UUID PRIMARY KEY,

    run_id UUID NOT NULL
        REFERENCES strategy_lab.experiment_run(run_id)
        ON DELETE RESTRICT,

    exchange CHAR(2) NOT NULL,
    canonical_id CHAR(6) NOT NULL,

    signal_date DATE NOT NULL,
    signal_type TEXT NOT NULL,

    decision_status TEXT NOT NULL,

    feature_values JSONB NOT NULL,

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

CREATE INDEX IF NOT EXISTS idx_run_signal_security_date
    ON strategy_lab.run_signal(
        run_id, exchange, canonical_id, signal_date
    );

-- ============================================
-- 5. 订单与成交（v0.1 结构）
-- ============================================

CREATE TABLE IF NOT EXISTS strategy_lab.run_order (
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

CREATE TABLE IF NOT EXISTS strategy_lab.run_fill (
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

CREATE INDEX IF NOT EXISTS idx_run_fill_order
    ON strategy_lab.run_fill(order_id, fill_date);

-- ============================================
-- 6. 配对交易（v0.1 结构）
-- ============================================

CREATE TABLE IF NOT EXISTS strategy_lab.run_trade (
    trade_id UUID PRIMARY KEY,

    run_id UUID NOT NULL
        REFERENCES strategy_lab.experiment_run(run_id)
        ON DELETE RESTRICT,

    exchange CHAR(2) NOT NULL,
    canonical_id CHAR(6) NOT NULL,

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

CREATE INDEX IF NOT EXISTS idx_run_trade_security
    ON strategy_lab.run_trade(
        run_id, exchange, canonical_id, opened_date
    );

CREATE INDEX IF NOT EXISTS idx_run_trade_return
    ON strategy_lab.run_trade(run_id, net_return);

CREATE TABLE IF NOT EXISTS strategy_lab.run_trade_fill (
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
-- 7. 每日净值与绩效（v0.1 结构）
-- ============================================

CREATE TABLE IF NOT EXISTS strategy_lab.run_equity_point (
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

CREATE TABLE IF NOT EXISTS strategy_lab.run_summary (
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

    metrics_extra JSONB NOT NULL DEFAULT '{}',

    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ============================================
-- 8. RunPackage 产物表（超出 v0.1 设计的补充）
--
-- 完整 RunPackage JSONB，供 nooshare 产品层按 run 一次加载。
-- 与结构化产物表同事务写入；不复制行情（校验器禁止 OHLCV）。
-- ============================================

CREATE TABLE IF NOT EXISTS strategy_lab.run_package (
    run_id UUID PRIMARY KEY
        REFERENCES strategy_lab.experiment_run(run_id)
        ON DELETE RESTRICT,

    schema_version INTEGER NOT NULL,

    package JSONB NOT NULL,

    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ============================================
-- 迁移（幂等）：删除已废弃的 run_package.fixture 列
--
-- 该列自 Phase 3a 起作为「测试夹具标记」预留，但从未有任何消费方：
-- 设计契约 architecture/run-package-contract.md 未定义它，API 端点查出后
-- 也不返回该值，DEV 全部 35 条记录均为 false。研究数据是否可信应由数据本身
-- 的血缘（factor_set_id / build_id / data_version）表达，而不是一个布尔位。
-- 因此移除以避免误用。
-- ============================================

ALTER TABLE strategy_lab.run_package
    DROP COLUMN IF EXISTS fixture;

-- ============================================
-- 数据规则（v0.1 延续）
-- 1. Run 永远不覆盖：产物表一律 INSERT，无 ON CONFLICT DO UPDATE
-- 2. 运行完成后产物不可修改；纠正错误新建修正运行
-- 3. 不复制上游行情：public.market_daily_adjusted_bar / indicators.* 是唯一行情来源
-- ============================================
