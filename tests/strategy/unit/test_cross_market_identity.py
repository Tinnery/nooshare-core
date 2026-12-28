"""G1: 跨市场同代码证券身份隔离（sh000001 vs sz000001）"""
import unittest

import pandas as pd

from nooshare_core.strategy.signal_filtering.signal_utils import generate_triggers


class TestCrossMarketIdentity(unittest.TestCase):
    def test_same_digits_different_market_no_pollution(self):
        """sh000001(index) 与 sz000001(stock) 的上穿/cooldown 必须独立。"""
        rows = []
        # sh: 缓慢上升，不超过 2.0
        for d, z in enumerate([1.0, 1.2, 1.5, 1.8, 1.9], 1):
            rows.append({"symbol": "sh000001", "code": "000001", "date": d,
                         "zscore_volume_zscore_20": z, "volume": 1000, "is_st": False})
        # sz: 在 d=3 上穿 2.0
        for d, z in enumerate([1.0, 1.5, 2.1, 2.3, 2.4], 1):
            rows.append({"symbol": "sz000001", "code": "000001", "date": d,
                         "zscore_volume_zscore_20": z, "volume": 2000, "is_st": False})
        panel = pd.DataFrame(rows).sort_values(["symbol", "date"]).reset_index(drop=True)
        result = generate_triggers(panel, entry_z=2.0, cooldown_days=2,
                                   zscore_cols=["zscore_volume_zscore_20"])
        sh_trig = result[result["symbol"] == "sh000001"]["trigger"].sum()
        sz_trig = result[result["symbol"] == "sz000001"]["trigger"].sum()
        self.assertEqual(sh_trig, 0, "sh000001 不应被 sz000001 的上穿污染")
        self.assertEqual(sz_trig, 1, "sz000001 应在 d=3 独立触发一次")

    def test_pre_close_by_symbol(self):
        """data_loader 层 pre_close 必须按完整 symbol 分组（模拟 panel 构建逻辑）。"""
        df = pd.DataFrame([
            {"symbol": "sh000001", "code": "000001", "date": 1, "close": 10.0},
            {"symbol": "sh000001", "code": "000001", "date": 2, "close": 11.0},
            {"symbol": "sz000001", "code": "000001", "date": 1, "close": 100.0},
            {"symbol": "sz000001", "code": "000001", "date": 2, "close": 110.0},
        ]).sort_values(["symbol", "date"])
        df["pre_close"] = df.groupby("symbol")["close"].shift(1)
        sh = df[df["symbol"] == "sh000001"].iloc[1]
        sz = df[df["symbol"] == "sz000001"].iloc[1]
        self.assertEqual(sh["pre_close"], 10.0)
        self.assertEqual(sz["pre_close"], 100.0)
        self.assertNotEqual(sh["pre_close"], sz["pre_close"])


if __name__ == "__main__":
    unittest.main()
