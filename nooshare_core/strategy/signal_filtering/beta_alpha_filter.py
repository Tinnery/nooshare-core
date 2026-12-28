"""Beta-Alpha 信号过滤器。

过滤 beta 伪装的 alpha 信号，提高信号质量。

过滤规则：
1. 信号前超额收益过滤：排除信号前 N 天超额收益 > 阈值的信号（避免追高被套）
2. 行业集中度过滤：限制同一行业每天的信号数量（避免板块轮动）
"""
import logging
from datetime import date, timedelta

import pandas as pd
import numpy as np

from nooshare_core.warehouse.repositories.market import beta_alpha

log = logging.getLogger(__name__)


class BetaAlphaFilter:
    """Beta-Alpha 信号过滤器。"""
    
    def __init__(
        self,
        excess_return_threshold: float = 0.05,  # 5%
        max_per_industry: int = 3,
        benchmark: str = 'sh000300',
        pre_days: int = 5,
    ):
        """初始化过滤器。
        
        Args:
            excess_return_threshold: 信号前超额收益阈值（默认 5%）
            max_per_industry: 每个行业每天最多保留的信号数（默认 3）
            benchmark: 基准指数 symbol（默认沪深300）
            pre_days: 信号前观察天数（默认 5 天）
        """
        self.excess_return_threshold = excess_return_threshold
        self.max_per_industry = max_per_industry
        self.benchmark = benchmark
        self.pre_days = pre_days
    
    def filter_signals(
        self,
        signals: pd.DataFrame,
        verbose: bool = False,
    ) -> tuple[pd.DataFrame, pd.DataFrame]:
        """过滤信号。
        
        Args:
            signals: 信号 DataFrame，必须包含列：
                - symbol: 股票代码（如 sh600879）
                - signal_date: 信号日期（date 类型）
                - zscore_value: Z-score 值
            verbose: 是否打印详细信息
        
        Returns:
            (filtered_signals, filter_report)
            - filtered_signals: 过滤后的信号
            - filter_report: 过滤报告（包含每个信号的过滤原因）
        """
        if signals.empty:
            return signals, pd.DataFrame()
        
        # 创建副本，避免修改原始数据
        df = signals.copy()
        
        # 确保 signal_date 是 date 类型
        # 数据库中日期是整数格式（20240930），需要先转换为字符串再解析
        def _parse_date(d):
            if isinstance(d, int):
                s = str(d)
                return date(int(s[:4]), int(s[4:6]), int(s[6:8]))
            elif isinstance(d, str):
                parts = d.split('-')
                if len(parts) == 3:
                    return date(int(parts[0]), int(parts[1]), int(parts[2]))
                # YYYYMMDD format
                return date(int(d[:4]), int(d[4:6]), int(d[6:8]))
            elif isinstance(d, date):
                return d
            elif isinstance(d, pd.Timestamp):
                return d.date()
            else:
                return pd.to_datetime(d).date()
        
        df['signal_date'] = df['signal_date'].apply(_parse_date)
        
        # 计算信号前超额收益
        df = self._calculate_pre_signal_excess_return(df)
        
        # 应用过滤规则
        df['excess_return_pass'] = df['pre_excess_return'] < self.excess_return_threshold
        
        # 行业集中度过滤
        df = self._apply_industry_concentration_filter(df)
        
        # 综合过滤结果
        df['pass_filter'] = df['excess_return_pass'] & df['industry_concentration_pass']
        
        # 生成过滤报告
        filter_report = self._generate_filter_report(df)
        
        if verbose:
            self._print_filter_summary(df, filter_report)
        
        # 返回过滤后的信号
        filtered = df[df['pass_filter']].copy()
        
        log.info(
            "Beta-alpha filter: %d/%d signals passed (%.1f%%)",
            len(filtered), len(df), 100 * len(filtered) / len(df) if len(df) > 0 else 0
        )
        
        return filtered, filter_report
    
    def _calculate_pre_signal_excess_return(self, df: pd.DataFrame) -> pd.DataFrame:
        """计算信号前超额收益。
        
        Args:
            df: 信号 DataFrame
        
        Returns:
            添加了 pre_excess_return 列的 DataFrame
        """
        excess_returns = []
        
        for _, row in df.iterrows():
            symbol = row['symbol']
            signal_date = row['signal_date']
            
            # 计算信号前 N 天的日期范围
            pre_date = signal_date - timedelta(days=self.pre_days * 2)  # 考虑周末
            pre_date_int = int(pre_date.strftime('%Y%m%d'))
            signal_date_int = int(signal_date.strftime('%Y%m%d'))
            
            stock_df = beta_alpha.read_stock_close(symbol, pre_date_int, signal_date_int)
            benchmark_df = beta_alpha.read_benchmark_close(
                self.benchmark, pre_date_int, signal_date_int
            )
            
            # 计算超额收益
            if len(stock_df) >= 2 and len(benchmark_df) >= 2:
                # 信号前价格（查询范围第一天）
                stock_pre_close = stock_df.iloc[0]['close']
                stock_signal_close = stock_df.iloc[-1]['close']
                
                benchmark_pre_close = benchmark_df.iloc[0]['close']
                benchmark_signal_close = benchmark_df.iloc[-1]['close']
                
                # 计算收益
                stock_return = (stock_signal_close / stock_pre_close) - 1
                benchmark_return = (benchmark_signal_close / benchmark_pre_close) - 1
                excess_return = stock_return - benchmark_return
                
                excess_returns.append(excess_return)
            else:
                excess_returns.append(np.nan)
        
        df['pre_excess_return'] = excess_returns
        
        return df
    
    def _apply_industry_concentration_filter(self, df: pd.DataFrame) -> pd.DataFrame:
        """应用行业集中度过滤。
        
        对每个交易日，按行业分组信号，如果某个行业的信号数量超过阈值，
        则按 zscore_value 降序保留前 max_per_industry 个，其余标记为不通过。
        
        数据来源：ju.industry（证监会行业分类，source='zjw'）
        
        Args:
            df: 信号 DataFrame
        
        Returns:
            添加了 industry_concentration_pass 列的 DataFrame
        """
        # 初始化通过标记
        df['industry_concentration_pass'] = True
        
        # 查询所有信号股票的行业分类
        symbols = df['symbol'].unique().tolist()
        if not symbols:
            return df
        
        # 提取 stock_code（去掉交易所前缀 sh/sz/bj）
        # symbol 格式：sh600008, sz000001, bj920263
        # stock_code 格式：600008, 000001, 920263
        stock_codes = [s[2:] for s in symbols]
        
        try:
            industry_df = beta_alpha.read_industry_names(stock_codes)
        except Exception as e:
            log.warning(f"查询行业分类失败: {e}，跳过行业集中度过滤")
            return df
        
        # 如果没有行业数据，跳过过滤
        if industry_df.empty:
            log.warning("没有行业分类数据，跳过行业集中度过滤")
            return df
        
        # 为 df 添加临时 stock_code 列用于 merge
        df['_stock_code'] = df['symbol'].str[2:]
        
        # 合并行业信息到主 DataFrame
        df = df.merge(industry_df, left_on='_stock_code', right_on='stock_code', how='left')
        
        # 删除临时列
        df = df.drop(columns=['_stock_code', 'stock_code'])
        
        # 按日期和行业分组，计算每个组的信号数量
        for signal_date in df['signal_date'].unique():
            date_mask = df['signal_date'] == signal_date
            date_df = df[date_mask]
            
            # 按行业分组
            for industry in date_df['industry_name'].dropna().unique():
                industry_mask = date_mask & (df['industry_name'] == industry)
                industry_signals = df[industry_mask]
                
                # 如果信号数量超过阈值
                if len(industry_signals) > self.max_per_industry:
                    # 按 zscore_value 降序排序，保留前 max_per_industry 个
                    sorted_indices = industry_signals.sort_values(
                        'zscore_value', ascending=False
                    ).index
                    
                    # 标记超出阈值的信号为不通过
                    reject_indices = sorted_indices[self.max_per_industry:]
                    df.loc[reject_indices, 'industry_concentration_pass'] = False
                    
                    log.info(
                        f"日期 {signal_date} 行业 {industry} 信号数 {len(industry_signals)} "
                        f"超过阈值 {self.max_per_industry}，拒绝 {len(reject_indices)} 个"
                    )
        
        return df
    
    def _generate_filter_report(self, df: pd.DataFrame) -> pd.DataFrame:
        """生成过滤报告。
        
        Args:
            df: 带有过滤结果的 DataFrame
        
        Returns:
            过滤报告 DataFrame
        """
        report = df[[
            'symbol', 'signal_date', 'zscore_value',
            'pre_excess_return', 'excess_return_pass',
            'industry_concentration_pass', 'pass_filter'
        ]].copy()
        
        # 添加过滤原因
        reasons = []
        for _, row in report.iterrows():
            reason_parts = []
            if not row['excess_return_pass']:
                reason_parts.append(f"pre_excess_return={row['pre_excess_return']:.2%} >= {self.excess_return_threshold:.2%}")
            if not row['industry_concentration_pass']:
                reason_parts.append("industry_concentration")
            
            if row['pass_filter']:
                reasons.append("PASS")
            else:
                reasons.append("REJECT: " + ", ".join(reason_parts))
        
        report['reason'] = reasons
        
        return report
    
    def _print_filter_summary(self, df: pd.DataFrame, report: pd.DataFrame):
        """打印过滤摘要。
        
        Args:
            df: 带有过滤结果的 DataFrame
            report: 过滤报告
        """
        total = len(df)
        passed = df['pass_filter'].sum()
        rejected = total - passed
        
        print("\n" + "=" * 80)
        print("Beta-Alpha Filter Summary")
        print("=" * 80)
        print(f"Total signals: {total}")
        print(f"Passed: {passed} ({100 * passed / total:.1f}%)")
        print(f"Rejected: {rejected} ({100 * rejected / total:.1f}%)")
        print()
        
        # 打印被拒绝的信号
        rejected_df = report[~report['pass_filter']]
        if not rejected_df.empty:
            print("Rejected signals:")
            for _, row in rejected_df.iterrows():
                print(f"  {row['symbol']} @ {row['signal_date']}: {row['reason']}")
        
        print("=" * 80 + "\n")
