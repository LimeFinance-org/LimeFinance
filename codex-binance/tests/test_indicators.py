import unittest

from binance_bot.indicators import atr_breakout_signal, baseline_signal, compute_indicators
from binance_bot.models import Candle


def candle(index: int, close: float) -> Candle:
    return Candle(index * 60_000, close, close + 1, close - 1, close, 1.0, index * 60_000 + 59_999, close, 1)


class IndicatorTests(unittest.TestCase):
    def test_atr_breakout_uses_compression_and_open_plus_multiple(self) -> None:
        rows = []
        for index in range(60):
            # The older range is noisy and the recent range contracts; the
            # latest row is the in-progress bar whose open is the anchor.
            width = 3.0 if index < 40 else 1.0
            open_price = 100.0
            rows.append(
                Candle(
                    index * 60_000,
                    open_price,
                    open_price + width,
                    open_price - width,
                    open_price,
                    1.0,
                    index * 60_000 + 59_999,
                    100.0,
                    1,
                )
            )
        signal = atr_breakout_signal(
            "BTCUSDT",
            {"15m": tuple(rows)},
            current_price=106.0,
            interval="15m",
            short_period=20,
            long_period=50,
            multiplier=2.5,
        )
        self.assertEqual(signal.direction, "LONG")
        self.assertGreaterEqual(signal.strength, 0.65)
        self.assertIn("ATR压缩后向上突破", signal.reason)
        self.assertEqual(signal.metadata["strategy"], "atr_breakout")
        self.assertEqual(signal.metadata["interval"], "15m")
        self.assertTrue(signal.metadata["triggered"])
        self.assertAlmostEqual(float(signal.metadata["multiplier"]), 2.5)

    def test_atr_breakout_rejects_expanded_volatility(self) -> None:
        rows = tuple(
            Candle(
                index * 60_000,
                100.0,
                103.0,
                97.0,
                100.0,
                1.0,
                index * 60_000 + 59_999,
                100.0,
                1,
            )
            for index in range(60)
        )
        signal = atr_breakout_signal(
            "BTCUSDT",
            {"15m": rows},
            current_price=110.0,
            interval="15m",
            short_period=20,
            long_period=50,
            multiplier=2.5,
        )
        self.assertEqual(signal.direction, "FLAT")
        self.assertIn("ATR扩张过滤", signal.reason)
        self.assertFalse(signal.metadata["filterPassed"])

    def test_atr_breakout_keeps_intrabar_touch_after_price_retraces(self) -> None:
        rows = []
        for index in range(60):
            width = 3.0 if index < 40 else 1.0
            high = 106.0 if index == 59 else 100.0 + width
            rows.append(
                Candle(
                    index * 60_000,
                    100.0,
                    high,
                    100.0 - width,
                    104.0 if index == 59 else 100.0,
                    1.0,
                    index * 60_000 + 59_999,
                    104.0 if index == 59 else 100.0,
                    1,
                )
            )
        signal = atr_breakout_signal(
            "BTCUSDT",
            {"15m": tuple(rows)},
            current_price=104.0,
            interval="15m",
            short_period=20,
            long_period=50,
            multiplier=2.5,
        )
        self.assertEqual(signal.direction, "LONG")
        self.assertEqual(signal.metadata["triggeredBy"], "anchor_high")
        self.assertTrue(signal.metadata["triggered"])

    def test_uptrend_signal_is_directional(self) -> None:
        rows = tuple(candle(index, 100.0 + index) for index in range(40))
        indicators = compute_indicators({"1m": rows, "5m": rows, "1h": rows})
        signal = baseline_signal("BTCUSDT", indicators, ticker_change_pct=2.0)
        self.assertEqual(signal.direction, "LONG")
        self.assertGreater(signal.strength, 0.0)
        self.assertIsNotNone(indicators["1m"]["atr"])
        self.assertGreater(float(indicators["1m"]["atrPct"]), 0.0)

    def test_insufficient_data_is_flat(self) -> None:
        indicators = compute_indicators({"1m": (candle(0, 100.0),)})
        signal = baseline_signal("BTCUSDT", indicators)
        self.assertEqual(signal.direction, "FLAT")

    def test_large_account_factor_conflict_blocks_signal(self) -> None:
        rows = tuple(candle(index, 100.0 + index) for index in range(40))
        indicators = compute_indicators({"1m": rows, "5m": rows, "1h": rows})
        signal = baseline_signal(
            "BTCUSDT",
            indicators,
            extended={
                "topLongShortAccountRatio": [{"longShortRatio": "0.8"}],
                "topLongShortPositionRatio": [{"longShortRatio": "0.8"}],
            },
        )
        self.assertEqual(signal.direction, "FLAT")


if __name__ == "__main__":
    unittest.main()
