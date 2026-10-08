import unittest
from dataclasses import replace
from unittest.mock import patch
from urllib.parse import quote

import app


class UnicodeSymbolTests(unittest.TestCase):
    @staticmethod
    def _operation(side, quantity, order_time):
        return replace(
            app.Operation.from_api(
                {
                    "symbol": "龙虾USDT",
                    "side": side,
                    "type": "MARKET",
                    "positionSide": "BOTH",
                    "executedQty": quantity,
                    "avgPrice": "0.08",
                    "totalPnl": "0",
                    "orderTime": order_time,
                    "orderUpdateTime": order_time,
                }
            ),
            source_id="4908633203782592768",
            source_label="玄冥",
        )

    def test_operation_parser_accepts_binance_chinese_contract(self):
        operation = app.Operation.from_api(
            {
                "symbol": "龙虾USDT",
                "side": "BUY",
                "type": "MARKET",
                "positionSide": "LONG",
                "executedQty": "324",
                "avgPrice": "0.080258",
                "totalPnl": "0",
                "orderTime": 1788278411677,
                "orderUpdateTime": 1788278411677,
            }
        )
        self.assertEqual(operation.symbol, "龙虾USDT")
        self.assertTrue(app._is_valid_symbol(operation.symbol))

    def test_public_price_request_percent_encodes_unicode_symbol(self):
        client = app.BinancePublicClient()
        urls = []

        def fake_json_request(request):
            urls.append(request.full_url)
            return {"markPrice": "0.08"}

        client._json_request = fake_json_request
        self.assertEqual(client.fetch_mark_price("龙虾USDT"), app.Decimal("0.08"))
        self.assertIn(quote("龙虾USDT"), urls[0])

    def test_operations_fetch_keeps_unicode_symbol_rows(self):
        client = app.BinancePublicClient()
        client._json_request = lambda _request: {
            "code": "000000",
            "success": True,
            "data": {
                "list": [
                    {
                        "symbol": "龙虾USDT",
                        "side": "BUY",
                        "type": "MARKET",
                        "positionSide": "BOTH",
                        "executedQty": 324,
                        "avgPrice": 0.080258,
                        "totalPnl": 0,
                        "orderTime": 1788278411677,
                        "orderUpdateTime": 1788278411677,
                    }
                ]
            },
        }
        operations = client.fetch_operations("4908633203782592768")
        self.assertEqual(len(operations), 1)
        self.assertEqual(operations[0].symbol, "龙虾USDT")

    def test_exchange_info_leverage_discovery_keeps_unicode_perpetual(self):
        trader = app.BinanceFuturesTrader.__new__(app.BinanceFuturesTrader)
        trader.base_url = app.FUTURES_BASE_URL
        trader.timeout_seconds = 15
        exchange_info = {
            "symbols": [
                {
                    "symbol": "龙虾USDT",
                    "status": "TRADING",
                    "contractType": "PERPETUAL",
                    "quoteAsset": "USDT",
                    "marginAsset": "USDT",
                }
            ]
        }
        with patch("app._fetch_json", return_value=exchange_info):
            self.assertEqual(
                trader.fetch_tradable_usdt_perpetual_symbols(), ["龙虾USDT"]
            )

    def test_signed_order_request_percent_encodes_unicode_symbol(self):
        trader = app.BinanceFuturesTrader(
            "test-key",
            "test-secret",
            clock=lambda: 1788278411677,
        )
        urls = []

        def fake_fetch_json(request, _timeout, _context):
            urls.append(request.full_url)
            return {"orderId": "123", "status": "NEW"}

        with patch("app._fetch_json", side_effect=fake_fetch_json):
            result = trader.place_market_order(
                "龙虾USDT",
                "BUY",
                "LONG",
                app.Decimal("1"),
                app.Decimal("1"),
                "lf-unicode-test",
            )
        self.assertEqual(result["orderId"], "123")
        self.assertIn(quote("龙虾USDT"), urls[0])

    def test_one_way_lead_rows_are_inferred_from_signed_net_quantity(self):
        operations = [
            self._operation("BUY", 10, 1),
            self._operation("BUY", 5, 2),
            self._operation("SELL", 6, 3),
            self._operation("SELL", 9, 4),
        ]
        labels = app.classify_operations(operations)
        self.assertEqual(
            [labels[item.fingerprint] for item in operations],
            ["开仓", "补仓", "减仓", "全部平仓"],
        )

    def test_one_way_lead_row_is_resolved_against_session_position(self):
        backend = app.LatestOperationsApp.__new__(app.LatestOperationsApp)
        operation = self._operation("BUY", 2, 1)
        context = {"session_positions": {}}
        self.assertEqual(
            backend._resolve_one_way_operation(operation, context).position_side,
            "LONG",
        )

        short = app.SessionPosition(leader_qty=app.Decimal("3"))
        context["session_positions"] = {
            "4908633203782592768|龙虾USDT|SHORT": short,
        }
        self.assertEqual(
            backend._resolve_one_way_operation(operation, context).position_side,
            "SHORT",
        )

    def test_one_way_monitoring_only_direction_uses_inferred_label(self):
        backend = app.LatestOperationsApp.__new__(app.LatestOperationsApp)
        buy = self._operation("BUY", 2, 1)
        sell = self._operation("SELL", 2, 2)
        self.assertEqual(
            backend._resolve_one_way_operation_for_label(buy, "开仓").position_side,
            "LONG",
        )
        self.assertEqual(
            backend._resolve_one_way_operation_for_label(sell, "开仓").position_side,
            "SHORT",
        )
        self.assertEqual(
            backend._resolve_one_way_operation_for_label(buy, "全部平仓").position_side,
            "SHORT",
        )
        self.assertEqual(
            backend._resolve_one_way_operation_for_label(sell, "减仓").position_side,
            "LONG",
        )


if __name__ == "__main__":
    unittest.main()
