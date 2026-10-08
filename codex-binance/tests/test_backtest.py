import unittest

from binance_bot.backtest import BacktestConfig, run_backtest
from binance_bot.models import Candle


def candles(values):
    result = []
    for index, value in enumerate(values):
        result.append(Candle(index * 60_000, value, value + 1, value - 1, value, 1.0, index * 60_000 + 59_999, 1.0, 1))
    return result


class BacktestTests(unittest.TestCase):
    def test_empty_data_is_neutral(self):
        result = run_backtest([])
        self.assertEqual(result.trade_count, 0)
        self.assertEqual(result.final_equity, result.initial_equity)

    def test_trend_backtest_returns_structured_result(self):
        values = list(range(100, 125)) + list(range(124, 150))
        result = run_backtest(
            candles(values),
            BacktestConfig(fast_period=3, slow_period=5, fee_rate=0.0, slippage_bps=0.0),
        )
        self.assertGreaterEqual(result.trade_count, 1)
        self.assertEqual(len(result.trades), result.trade_count)
        self.assertIsInstance(result.to_dict(), dict)


if __name__ == "__main__":
    unittest.main()
