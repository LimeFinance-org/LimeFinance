import tempfile
import threading
import time
import unittest
from pathlib import Path

from binance_bot.client import PublicMarketData
from binance_bot.config import config_from_mapping
from binance_bot.runner import fetch_market_data_batch
from binance_bot.storage import StateStore
from binance_bot.universe import SymbolUniverse


class FakeUniverseClient:
    def get_exchange_info(self):
        return {
            "symbols": [
                {"symbol": "BTCUSDT", "status": "TRADING", "contractType": "PERPETUAL", "quoteAsset": "USDT", "marginAsset": "USDT"},
                {"symbol": "ETHUSDT", "status": "TRADING", "contractType": "PERPETUAL", "quoteAsset": "USDT", "marginAsset": "USDT"},
                {"symbol": "异常USDT", "status": "TRADING", "contractType": "PERPETUAL", "quoteAsset": "USDT", "marginAsset": "USDT"},
                {"symbol": "XRPUSDT", "status": "TRADING", "contractType": "CURRENT_QUARTER", "quoteAsset": "USDT", "marginAsset": "USDT"},
                {"symbol": "ADAUSDT", "status": "BREAK", "contractType": "PERPETUAL", "quoteAsset": "USDT", "marginAsset": "USDT"},
            ]
        }

    def get_all_tickers_24h(self):
        return [
            {"symbol": "BTCUSDT", "quoteVolume": "20000000"},
            {"symbol": "ETHUSDT", "quoteVolume": "10000000"},
            {"symbol": "XRPUSDT", "quoteVolume": "50000000"},
        ]


class UniverseTests(unittest.TestCase):
    def test_filters_u_perpetual_and_strict_quote_volume_threshold(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "symbols": ["BTCUSDT"],
                    "symbolUniverseMode": "ALL_USDT_PERPETUAL",
                    "universeQuoteVolumeMin": 10_000_000,
                    "universeBatchSize": 1,
                },
                config_path=root / "config.json",
                project_dir=root,
            )
            universe = SymbolUniverse(config, StateStore(root / "state.json"))
            result = universe.resolve(FakeUniverseClient())
            self.assertEqual(result.managed_symbols, ("BTCUSDT", "ETHUSDT"))
            self.assertEqual(result.eligible_symbols, ("BTCUSDT",))
            self.assertEqual(result.scan_symbols, ("BTCUSDT",))
            self.assertEqual(result.errors, ())

    def test_rotates_batch_without_refetching_when_refresh_not_due(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "symbolUniverseMode": "ALL_USDT_PERPETUAL",
                    "universeQuoteVolumeMin": 0,
                    "universeBatchSize": 1,
                },
                config_path=root / "config.json",
                project_dir=root,
            )
            universe = SymbolUniverse(config, StateStore(root / "state.json"))
            client = FakeUniverseClient()
            first = universe.resolve(client)
            second = universe.resolve(client)
            self.assertEqual(first.scan_symbols, ("BTCUSDT",))
            self.assertEqual(second.scan_symbols, ("ETHUSDT",))
            self.assertFalse(second.refreshed)

    def test_market_batch_uses_bounded_concurrency_and_preserves_failures(self):
        class BatchClient:
            def __init__(self):
                self.active = 0
                self.maximum = 0
                self.lock = threading.Lock()

            def fetch_market_data(self, symbol, intervals, limit, *, include_extended=False):
                with self.lock:
                    self.active += 1
                    self.maximum = max(self.maximum, self.active)
                try:
                    time.sleep(0.01)
                    if symbol == "FAILUSDT":
                        raise RuntimeError("synthetic failure")
                    return PublicMarketData({}, {"symbol": symbol}, {}, {}, ())
                finally:
                    with self.lock:
                        self.active -= 1

        client = BatchClient()
        results, failures = fetch_market_data_batch(
            client,
            ("AUSDT", "BUSDT", "FAILUSDT"),
            ("1m",),
            20,
            include_extended=False,
            workers=2,
        )
        self.assertEqual(tuple(results), ("AUSDT", "BUSDT"))
        self.assertIn("FAILUSDT", failures)
        self.assertLessEqual(client.maximum, 2)


if __name__ == "__main__":
    unittest.main()
