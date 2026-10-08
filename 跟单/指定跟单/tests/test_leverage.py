import threading
import unittest
from unittest.mock import patch

import app
import web_app


class LeverageApiTests(unittest.TestCase):
    @staticmethod
    def _trader():
        trader = app.BinanceFuturesTrader.__new__(app.BinanceFuturesTrader)
        trader._max_leverage_cache = {}
        trader._max_leverage_lock = threading.Lock()
        trader.base_url = app.FUTURES_BASE_URL
        trader.timeout_seconds = 15
        return trader

    def test_max_leverage_accepts_symbol_filtered_list_response(self):
        trader = self._trader()
        calls = []

        def signed(method, path, params):
            calls.append((method, path, params))
            return [
                {
                    "symbol": "SOLUSDT",
                    "brackets": [
                        {"initialLeverage": 20},
                        {"initialLeverage": 10},
                    ],
                }
            ]

        trader._signed_request = signed
        self.assertEqual(trader.fetch_max_initial_leverage("SOL"), 20)
        self.assertEqual(calls[0][0:2], ("GET", "/fapi/v1/leverageBracket"))
        self.assertEqual(calls[0][2], {"symbol": "SOLUSDT"})

    def test_target_is_clipped_before_change_leverage_request(self):
        trader = self._trader()
        calls = []

        def signed(method, path, params):
            calls.append((method, path, params))
            if path.endswith("leverageBracket"):
                return {
                    "symbol": "XRPUSDT",
                    "brackets": [{"initialLeverage": 10}],
                }
            return {"symbol": "XRPUSDT", "leverage": 10}

        trader._signed_request = signed
        result = trader.set_initial_leverage_capped("XRPUSDT", 20)
        self.assertEqual(result["requested"], 20)
        self.assertEqual(result["max"], 10)
        self.assertEqual(result["leverage"], 10)
        self.assertEqual(calls[-1][0:2], ("POST", "/fapi/v1/leverage"))
        self.assertEqual(calls[-1][2]["symbol"], "XRPUSDT")
        self.assertEqual(calls[-1][2]["leverage"], 10)

    def test_non_integer_leverage_is_rejected(self):
        trader = self._trader()
        trader._signed_request = lambda *_args, **_kwargs: None
        with self.assertRaises(ValueError):
            trader.change_initial_leverage("BTCUSDT", "20.5")

    def test_batch_leverage_uses_one_all_symbol_bracket_request(self):
        trader = self._trader()
        calls = []

        def signed(method, path, params):
            calls.append((method, path, params))
            if path.endswith("leverageBracket"):
                self.assertEqual(params, {})
                return [
                    {"symbol": "BTCUSDT", "brackets": [{"initialLeverage": 125}]},
                    {"symbol": "SOLUSDT", "brackets": [{"initialLeverage": 10}]},
                ]
            return {
                "symbol": params["symbol"],
                "leverage": params["leverage"],
            }

        trader._signed_request = signed
        results = trader.set_initial_leverages_capped(
            {"BTCUSDT": 100, "SOLUSDT": 20}
        )
        self.assertEqual(len([call for call in calls if call[1].endswith("leverageBracket")]), 1)
        self.assertEqual(results[0]["leverage"], 100)
        self.assertEqual(results[1]["max"], 10)
        self.assertEqual(results[1]["leverage"], 10)

    def test_tradable_usdt_perpetual_symbols_excludes_non_trading_and_non_usdt(self):
        trader = self._trader()
        exchange_info = {
            "symbols": [
                {"symbol": "BTCUSDT", "status": "TRADING", "contractType": "PERPETUAL", "quoteAsset": "USDT", "marginAsset": "USDT"},
                {"symbol": "ETHUSDT", "status": "TRADING", "contractType": "PERPETUAL", "quoteAsset": "USDT", "marginAsset": "USDT"},
                {"symbol": "SOLUSDC", "status": "TRADING", "contractType": "PERPETUAL", "quoteAsset": "USDC", "marginAsset": "USDC"},
                {"symbol": "OLDUSDT", "status": "BREAK", "contractType": "PERPETUAL", "quoteAsset": "USDT", "marginAsset": "USDT"},
                {"symbol": "DELIVERYUSDT", "status": "TRADING", "contractType": "CURRENT_QUARTER", "quoteAsset": "USDT", "marginAsset": "USDT"},
            ]
        }
        with patch("app._fetch_json", return_value=exchange_info):
            self.assertEqual(
                trader.fetch_tradable_usdt_perpetual_symbols(),
                ["BTCUSDT", "ETHUSDT"],
            )

    def test_web_dialog_applies_fixed_account_wide_defaults_without_config_persistence(self):
        class FakeTrader:
            def __init__(self):
                self.calls = []

            def fetch_tradable_usdt_perpetual_symbols(self):
                return ["SOLUSDT", "ETHUSDT", "BTCUSDT"]

            def set_initial_leverages_capped(self, requested, *, on_progress=None):
                self.calls.append(dict(requested))
                rows = []
                for index, (symbol, target) in enumerate(requested.items(), start=1):
                    if on_progress:
                        on_progress(index, len(requested), symbol)
                    rows.append(
                        {
                            "symbol": symbol,
                            "requested": target,
                            "max": 125 if symbol != "SOLUSDT" else 20,
                            "leverage": min(target, 20 if symbol == "SOLUSDT" else 125),
                        }
                    )
                return rows

        backend = web_app.WebMonitorBackend.__new__(web_app.WebMonitorBackend)
        backend._running = True
        backend._runtime_settings_lock = threading.RLock()
        backend._last_leverage_results = []
        backend._active_follow_ctx = {
            "trader": FakeTrader(),
        }
        backend._set_status = lambda *_args, **_kwargs: None

        settings = backend.get_leverage_settings()
        self.assertEqual(settings["btc_eth_leverage"], 100)
        self.assertIsNone(settings["last_run"])
        result = backend.update_leverage_settings({})
        self.assertTrue(result["ok"])
        self.assertEqual(
            backend._active_follow_ctx["trader"].calls,
            [{"BTCUSDT": 100, "ETHUSDT": 100, "SOLUSDT": 20}],
        )
        self.assertEqual(result["success"], 3)
        # The one-shot action stores only last-run feedback in memory; it has
        # no configuration writer and does not accept user overrides.
        self.assertEqual(backend.get_leverage_settings()["last_run"]["total"], 3)


if __name__ == "__main__":
    unittest.main()
