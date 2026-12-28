"""历史股票池（Universe）领域层 —— 研究样本的身份，不是交易规则，也不是 Thesis 参数。

模块职责：

  * ``definition.py``  研究范围的身份（资产类别、交易所、显式排除项），不带运行日期；
  * ``membership.py``  单只证券的历史成员有效区间（左闭右开）；
  * ``builder.py``     Definition + Listing Facts + 请求区间 → 成员区间（纯计算，无 DB）；
  * ``dataset.py``     有独立身份与内容哈希的不可变结果；
  * ``catalog.py``     内置 Definition 的静态索引；
  * ``run_universe.py`` GenerateSignalRun 的运行期成员视图（Dataset 适配与 Legacy 静态适配）。

持久化与数据读取不在此目录：Source Adapter / Writer / Reader 在
``nooshare_core.strategy/infrastructure/``，生成 Task 在 ``nooshare_core.strategy/tasks/``。
"""
