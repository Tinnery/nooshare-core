"""G2 Phase 4/6 Run Disclosure 草案（Phase 7 提交前必须完整落盘）。

每条 = {id, item, fact, handling, gap}，事实全部为本次实测（pro）。
"""
from __future__ import annotations

DISCLOSURES: list[dict[str, str]] = [
    {
        "id": "D-AUCTION",
        "item": "竞价桶表达：单点升格 [m, m+1) 区间",
        "fact": "TimeBarPayload 拒绝 interval_end<=interval_start（marketdata.py:185-189，"
                "Phase 5 G6-1 实测）→ 09:25/11:30/15:00 竞价单点桶在现行契约下"
                "不可表达为零长区间。",
        "handling": "适配器将竞价桶升格为 [m, m+1)（OHLC=竞价价，available_at=m+1），"
                    "metadata 标 auction=open|am_close|close。不虚构交易时段：09:25 桶"
                    "数据全部是 09:25 真实撮合（无前视）；15:00 桶 available_at=15:01 "
                    "位于决策网格（≤14:55）之后，仅作日末收盘撮合执行位。"
                    "driver 到期触发时刻取当日最后一根**连续竞价** Bar 收盘，"
                    "竞价桶不作到期判定点。",
        "gap": "与 time-chain R3 原措辞「不得给 15:00 造 15:01」存在表达冲突（契约层"
               "已证伪零长方案，pit-audit Amendment 已确认）。本实现按任务书 Phase 4 "
               "指令 [15:00,15:01) 执行。",
    },
    {
        "id": "D-TAIL",
        "item": "stock 尾桶豁免（14:58/14:59 非缺失）",
        "fact": "A 股沪深主板连续竞价 14:57 截止，14:57–15:00 为收盘集合竞价；"
                "stock 类 14:58/14:59 恒无数据（data-auditor 全表实测：含 14:58 桶的"
                "正常股票 5,331 只——机械 240 连续桶检查会全判缺桶）。",
        "handling": "期望集 E_task = {09:25} ∪ [09:30,11:30) ∪ [13:00,14:57) ∪ {15:00}"
                    "（任务书逐字）；实现集 E_impl = E_task ∪ {11:30}。11:30:00 是真实"
                    "成交标签（实测 36/36 全有，time-chain §2 edge 桶 15,434 行），"
                    "任务书遗漏而非排除；差异仅此一个标签，两口径常量均在 params。"
                    "5m/15m/30m 尾段上卷桶按 E∩区间 判 COMPLETE（rollup_is_complete）。",
        "gap": "14:57:00 标签在实测 CSV 中存在（36/36），亦保留为常规桶（is_continuous"
               " 覆盖 [13:00,15:00) 全含 14:57）——E_task 与实现判定在 14:57 上"
               "同源无冲突（属常规区间）。",
    },
    {
        "id": "D-SIGNAL-ID",
        "item": "分钟信号身份无法落 strategy_lab.run_signal",
        "fact": "run_signal.signal_date 是 date 类型（Phase 1 核实），无法承载分钟"
                "时点；本轮不改 schema、不写 DB。",
        "handling": "signal_id = g2:{rule}:{symbol}:{YYYYMMDD}T{HHMM}（params.signal_id"
                    " 确定性构造），完整保留在 DecisionEvent.source_signal_ids、"
                    "TargetPortfolio.signal_ids 与 Run Artifact JSON（G2MinuteRun."
                    "exit_audit 记录退出侧分钟身份）。",
        "gap": "DB 持久化缺口留待后续 schema 变更（新增 available_at timestamptz 列）"
               "，Phase 7 Run 不写库。",
    },
    {
        "id": "D-PARTIAL",
        "item": "PARTIAL 桶不生成、UNKNOWN 不蒙混",
        "fact": "slices_from_events 对 PARTIAL 是 raise（intraday.py:147-150，整 Run 崩）；"
                "completeness=UNKNOWN 内核不拦（Phase 5 G9-3 实测）。",
        "handling": "适配器输出恒 COMPLETE；无法确证完整的桶直接不生成事件并计数"
                    "（AdapterStats 留痕进 Dataset Manifest）。",
        "gap": "无。",
    },
    {
        "id": "D-ST",
        "item": "ST 过滤在策略层 universe（内核分钟路径不可达）",
        "fact": "IntervalSlice.to_bar 不映射 is_st（intraday.py:115-128），"
                "run_timebar_backtest 无 ST 入参 → 内核 ST 拒绝在分钟路径永不触发"
                "（Phase 5 G3-3 实测，lead 裁决不改内核）。",
        "handling": "universe.filter_universe 按 market.listing_risk_status 段与窗口重叠"
                    "剔除（本次实测 5 日窗口 36 标的 0 命中；机制由历史段 fixture 单测"
                    "锁定：sz000536 2020-04-29..2021-05-11 等 12 段，psql 实查）。",
        "gap": "st_status_pit 为日粒度（PIT-1）；窗口内无反例样本（PIT-2）。",
    },
    {
        "id": "D-EXIT-SEMANTICS",
        "item": "退出规则口径（可达性 / 双穿歧义 / 收益基准）",
        "fact": "kernel.py:121 按策略声明的单一 reason 选 trigger_price；"
                "execution.py:221-224 touch 型不校验 trigger_price∈[low,high]；"
                "无 bar 内路径重建（Phase 5 G5 实测）。",
        "handling": "策略侧判定式镜像日线精确版 gap/touch 二分（units/decision.py 同构）："
                    "开盘越过→gap（内核用执行区间 open 成交）；盘中触及→touch（声明价="
                    "阈值，结构上必落 [low,high]，可达性由判定式保证）。"
                    "同 Bar 双穿 → 保守取 STOP_LOSS（TIE_BREAK）。驱动层对 STOP_LOSS"
                    " touch 意图遇执行区间开盘跳空穿越（open<=stop）时转为 gap，防止"
                    "不可达的冻结 stop 价成交（保守低估卖出所得）。"
                    "触发与成交全程 Raw：建仓价=Fill.price（含滑点 Raw），阈值=建仓价"
                    "×(1±比例)；净收益口径=内核 Trade.net_return（含 2.5/5/5bp 费用，"
                    "run_backtest_v2.py:43-44 STRATEGY_COST_MODEL）。",
        "gap": "touch 成交仍发生在下一区间执行时刻（NEXT_OPEN 代理框架内的阈值价），"
               "不是 bar 内精确时刻；disclosure 随 Run 落盘。",
    },
    {
        "id": "D-MAXHOLD",
        "item": "最大持有交易日口径",
        "fact": "无历史批准参数（experiment_config.py 查证表：strategy units/config/"
                "design docs 全查无 max_holding 定义）。",
        "handling": "G2 实验冻结值 max_holding_days=5（运行前落盘，禁止结果驱动调参）。"
                    "交易日计数（非分钟 Bar 数、非自然日）：买入日=第 1 天；到期触发"
                    "时刻=到期日最后一根连续竞价 Bar 收盘；建仓当日不检查退出"
                    "（max_holding=1 → 顺延至次交易日日末）；停牌日无 Bar → 不计入"
                    "持有天数；到期退出 reason=TARGET_WEIGHT + gap（内核既有枚举）。",
        "gap": "到期与止盈/止损同 Bar 时优先级 STOP>到期>TAKE（冻结）；到期意图当日被"
               "T+1/跌停拒 → 内核保留重试（Phase 5 G1-2 链已证），无绕过。",
    },
    {
        "id": "D-UNIVERSE",
        "item": "universe 收敛实测",
        "fact": "36 标的：tong.symbol_meta class=stock 36/36；canonical_symbol "
                "asset_class=stock 36/36（含 sh688041 科创板）；bj 前缀 0 只 → 剔除集"
                "为空（bj stock 全库 602 只，扩样时规则生效）。窗口内 ST 0 命中。",
        "handling": "收敛后 PV-2/4 冻结触发 74 条全部保留（74/74）。",
        "gap": "幸存者偏差按 PIT-3 披露；分钟链路无法表达退市证券历史区间。",
    },
    {
        "id": "D-DRIVER",
        "item": "分钟 Run 驱动 = intraday 推进语义的策略层镜像",
        "fact": "intraday.run_timebar_backtest 只接受静态 DecisionEvent 序列，无盘中"
                "路径依赖决策回调入口（engine 回调仅日线 Driver）；本轮禁止改内核。",
        "handling": "g2_minute/driver.py 逐条镜像 intraday.py:305-423 推进（同一"
                    "kernel.execute_step 唯一执行路径、P1-3 时间因果门禁、收尾 abandoned "
                    "留痕），在每时刻盯市后插入分钟收盘退出评估。内核零修改。",
        "gap": "镜像层与内核演进需同步维护；Phase 7 前建议 lead 裁决是否在内核开放分钟"
               "回调（本轮不动）。",
    },
    {
        "id": "D-X5E",
        "item": "X5-E pre_closes 注入",
        "fact": "构造法复用 run_backtest_v2.py:350-369（F=close_hfq/close，"
                "ratio=F(D-1)/F(D)，pre_close=Raw close(D-1)×ratio；ratio 不可得保留 "
                "NaN → 内核 LIMIT_REFERENCE_UNKNOWN 保守拒绝）。factor_set "
                "11111111-1111-4111-8111-111111111111 实测 status='validated'。",
        "handling": "pre_closes.build_pre_closes 生成 {(D_int, symbol): ref}，"
                    "5 日 × 36 标的实测 180/180 键齐备、0 NaN、全 ratio=1"
                    "（窗口内 0 除权日，pricing-split §3c）；D-1=20231229 实测在"
                    "daily_5d.csv（36/36）。除权路径由历史比值 fixture 单测覆盖。",
        "gap": "PIT-5：factor_set 发布时刻不可证明（沿用既有披露）。",
    },
    {
        "id": "R1-D-AUCTION",
        "item": "Phase 7 裁决：竞价桶升格 [m, m+1) 接受",
        "fact": "Phase 4+6 工程师上报：09:25/11:30/15:00 三桶升格为 [m, m+1) 区间表达。",
        "handling": "ACCEPTED。约束：09:25/11:30/15:00 三桶 metadata 必须标 "
                    "auction=open|am_close|close。15:00 桶 available_at=15:01 "
                    "仅作日末收盘执行位，不参与到期判定。",
        "gap": "无新增缺口；沿用 D-AUCTION 披露。",
    },
    {
        "id": "R2-D-TAIL",
        "item": "Phase 7 裁决：14:58/59 豁免 + 11:30 保留接受",
        "fact": "Phase 4+6 工程师上报：14:58/59 stock 类恒无数据（5,331 只全缺）；"
                "11:30 实测 36/36 全有。",
        "handling": "ACCEPTED。E_impl = E_task ∪ {11:30}，11:30 为真实成交标签"
                    "（任务书遗漏而非排除）。14:58/59 恒在期望集外，不生成事件。",
        "gap": "无新增缺口；沿用 D-TAIL 披露。",
    },
    {
        "id": "R3-D-DRIVER",
        "item": "Phase 7 裁决：driver.py 镜像 intraday 推进接受",
        "fact": "Phase 4+6 工程师上报：driver.py 逐条镜像 intraday.py:305-423 推进，"
                "同一 kernel.execute_step 唯一执行路径。",
        "handling": "ACCEPTED，本轮不改内核。driver.py 为策略层镜像，内核零修改。",
        "gap": "无新增缺口；沿用 D-DRIVER 披露。",
    },
    {
        "id": "R4-D-EXIT-SEMANTICS",
        "item": "Phase 7 裁决：保守 gap 转换接受",
        "fact": "Phase 4+6 工程师上报：STOP_LOSS touch 意图遇执行区间开盘跳空穿越"
                "（open<=stop）时转为 gap。",
        "handling": "ACCEPTED。仅 STOP_LOSS 适用（卖出方向）。TAKE_PROFIT 无需转换："
                    "open > take 时 touch 按 take 成交反而是保守口径。",
        "gap": "无新增缺口；沿用 D-EXIT-SEMANTICS 披露。",
    },
    {
        "id": "R5-D-MAXHOLD",
        "item": "Phase 7 裁决：同时刻多决策合并优先级冻结",
        "fact": "Phase 4+6 工程师上报：到期与止盈/止损同 Bar 时优先级 "
                "STOP > 到期 > TAKE。",
        "handling": "ACCEPTED。冻结优先级：STOP_LOSS > TARGET_WEIGHT(到期) > TAKE_PROFIT。"
                    "到期当日被 T+1/跌停拒 → 内核保留重试，无绕过。",
        "gap": "无新增缺口；沿用 D-MAXHOLD 披露。",
    },
]


def disclosures_dict() -> dict[str, dict[str, str]]:
    return {d["id"]: d for d in DISCLOSURES}
