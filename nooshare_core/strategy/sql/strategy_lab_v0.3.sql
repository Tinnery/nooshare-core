-- strategy_lab v0.3 增量迁移
-- 目标：支持退出事件（exit_event）的结构化持久化
-- 幂等性：所有操作使用 IF NOT EXISTS，可重复执行

-- 1. run_order 增加退出事件关联字段
ALTER TABLE strategy_lab.run_order
    ADD COLUMN IF NOT EXISTS exit_event_id UUID;

ALTER TABLE strategy_lab.run_order
    ADD COLUMN IF NOT EXISTS decision_reason TEXT;

-- 2. 创建退出事件表（记录路径依赖退出规则的触发详情）
CREATE TABLE IF NOT EXISTS strategy_lab.run_exit_event (
    exit_event_id UUID PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES strategy_lab.experiment_run(run_id),
    trade_id UUID NOT NULL,
    decision_date INT NOT NULL,
    reason TEXT NOT NULL,
    reference_price DOUBLE PRECISION,
    stop_price DOUBLE PRECISION,
    take_price DOUBLE PRECISION,
    status TEXT NOT NULL DEFAULT 'pending',
    CHECK (status IN ('pending', 'executed', 'partial', 'complete', 'abandoned')),
    CHECK (reason IN ('STOP_LOSS', 'TAKE_PROFIT', 'TARGET_WEIGHT', 'MANUAL'))
);

-- 3. 索引（幂等）
CREATE INDEX IF NOT EXISTS idx_run_exit_event_run_id ON strategy_lab.run_exit_event(run_id);
CREATE INDEX IF NOT EXISTS idx_run_exit_event_trade_id ON strategy_lab.run_exit_event(trade_id);
CREATE INDEX IF NOT EXISTS idx_run_order_exit_event_id ON strategy_lab.run_order(exit_event_id);
