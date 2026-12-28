-- strategy_lab v0.4 增量迁移：交易链身份关联完整性
-- 前置条件：v0.1 + v0.2_compat + v0.3 已应用
-- 执行环境：nooshare_dev（DEV 环境）
-- 执行日期：2026-11-26
-- 不修改 v0.1/v0.2/v0.3 文件

BEGIN;

-- ── 1. run_order 增加 trade_id 列（允许 NULL）────────────────────────────────
-- 语义：
--   - 首次 BUY 被拒绝：NULL（未形成 Trade）
--   - 首次 BUY 成交：产生 trade_id
--   - 所有 SELL：关联当前 Trade（即使订单被拒绝或没有成交）
--   - ExitEvent 对应的 SELL：同时带有 trade_id 和 exit_event_id
ALTER TABLE strategy_lab.run_order
    ADD COLUMN IF NOT EXISTS trade_id UUID;

COMMENT ON COLUMN strategy_lab.run_order.trade_id IS
    '关联的 Trade ID。BUY 首次被拒绝时为 NULL；SELL 必须非空（有 ExitEvent 时同时有 exit_event_id）。';

-- ── 2. run_exit_event 增加 (run_id, exit_event_id) 唯一索引──────────────────
-- 用途：支持 run_order(run_id, exit_event_id) 的外键引用
CREATE UNIQUE INDEX IF NOT EXISTS uq_run_exit_event_run_id_event_id
    ON strategy_lab.run_exit_event(run_id, exit_event_id);

-- ── 3. 三个 run-scoped composite 外键────────────────────────────────────────

-- 3a. run_exit_event(run_id, trade_id) -> run_trade(run_id, trade_id)
-- 语义：ExitEvent 必须属于同一个 Run 下已存在的 Trade
ALTER TABLE strategy_lab.run_exit_event
    ADD CONSTRAINT fk_run_exit_event_run_trade
    FOREIGN KEY (run_id, trade_id)
    REFERENCES strategy_lab.run_trade(run_id, trade_id)
    ON DELETE RESTRICT;

-- 3b. run_order(run_id, trade_id) -> run_trade(run_id, trade_id)
-- 语义：Order 的 trade_id 必须属于同一个 Run 下已存在的 Trade
-- 注意：trade_id 允许 NULL，外键对 NULL 值不生效
ALTER TABLE strategy_lab.run_order
    ADD CONSTRAINT fk_run_order_run_trade
    FOREIGN KEY (run_id, trade_id)
    REFERENCES strategy_lab.run_trade(run_id, trade_id)
    ON DELETE RESTRICT;

-- 3c. run_order(run_id, exit_event_id) -> run_exit_event(run_id, exit_event_id)
-- 语义：Order 的 exit_event_id 必须属于同一个 Run 下已存在的 ExitEvent
-- 注意：exit_event_id 允许 NULL，外键对 NULL 值不生效
-- 注意：使用 NOT VALID，因历史数据中存在 1 条悬空引用（exit_event_id 指向不存在的 UUID）
ALTER TABLE strategy_lab.run_order
    ADD CONSTRAINT fk_run_order_run_exit_event
    FOREIGN KEY (run_id, exit_event_id)
    REFERENCES strategy_lab.run_exit_event(run_id, exit_event_id)
    ON DELETE RESTRICT
    NOT VALID;

-- ── 4. CHECK 约束：exit_event_id 非空时的语义完整性──────────────────────────
-- 语义：如果 Order 关联了 ExitEvent，则必须是 SELL 订单且 trade_id 非空
-- 使用 NOT VALID：不因历史数据违反约束而阻断迁移；新数据受约束
ALTER TABLE strategy_lab.run_order
    ADD CONSTRAINT chk_run_order_exit_event_consistency
    CHECK (
        exit_event_id IS NULL
        OR (side = 'SELL' AND trade_id IS NOT NULL)
    ) NOT VALID;

COMMENT ON CONSTRAINT chk_run_order_exit_event_consistency ON strategy_lab.run_order IS
    'ExitEvent 非空时，订单必须是 SELL 且 trade_id 非空。NOT VALID 允许历史数据例外。';

-- ── 5. 索引优化（可选，但建议）───────────────────────────────────────────────
-- 用途：加速 run_order 按 trade_id 查询（Trade Detail 需要）
CREATE INDEX IF NOT EXISTS idx_run_order_trade_id
    ON strategy_lab.run_order(run_id, trade_id);

-- 用途：加速 run_exit_event 按 trade_id 查询
CREATE INDEX IF NOT EXISTS idx_run_exit_event_trade_id
    ON strategy_lab.run_exit_event(run_id, trade_id);

COMMIT;

-- ── 验证查询（执行后手动运行）────────────────────────────────────────────────
-- SELECT conname, contype, pg_get_constraintdef(oid)
-- FROM pg_constraint
-- WHERE conrelid IN ('strategy_lab.run_order'::regclass, 'strategy_lab.run_exit_event'::regclass)
-- ORDER BY conrelid::text, contype, conname;
