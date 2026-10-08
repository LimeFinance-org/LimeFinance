import hashlib
import hmac
import json
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from urllib.error import URLError
from urllib.parse import parse_qsl, urlsplit

from binance_bot.account import AccountSnapshot, PositionSnapshot, reconcile_positions
from binance_bot.auth_client import BinanceSignedClient, UnknownExecutionError
from binance_bot.client import BinanceAPIError
from binance_bot.config import config_from_mapping
from binance_bot.exchange_rules import SymbolRules
from binance_bot.execution import ExecutionPolicy, OrderExecutor, OrderIntent
from binance_bot.models import Signal
from binance_bot.risk import RiskEngine, RiskLatch


class FakeResponse:
    def __init__(self, payload):
        self.body = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def read(self):
        return self.body


class PrivateClientTests(unittest.TestCase):
    def test_signed_get_has_timestamp_and_valid_hmac(self):
        seen = []
        secret = "test-secret"

        def opener(request, timeout):
            seen.append(request)
            path = urlsplit(request.full_url).path
            if path.endswith("/time"):
                return FakeResponse({"serverTime": 1_700_000_000_000})
            return FakeResponse({"totalWalletBalance": "100", "totalMarginBalance": "100", "availableBalance": "90"})

        client = BinanceSignedClient("test-key", secret, opener=opener, time_sync_interval_seconds=300)
        result = client.get_account()
        self.assertEqual(result["totalWalletBalance"], "100")
        signed_request = seen[-1]
        self.assertEqual(signed_request.headers["X-mbx-apikey"], "test-key")
        query = dict(parse_qsl(urlsplit(signed_request.full_url).query))
        signature = query.pop("signature")
        payload = "&".join(f"{key}={value}" for key, value in query.items())
        expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
        self.assertEqual(signature, expected)
        self.assertIn("timestamp", query)

    def test_algo_order_endpoints_use_algo_api_and_client_algo_id(self):
        seen = []

        def opener(request, timeout):
            seen.append(request)
            path = urlsplit(request.full_url).path
            if path.endswith("/time"):
                return FakeResponse({"serverTime": 1_700_000_000_000})
            if path.endswith("/openAlgoOrders"):
                return FakeResponse([{"algoId": 7, "clientAlgoId": "lime_stop", "algoStatus": "NEW"}])
            return FakeResponse({"algoId": 7, "clientAlgoId": "lime_stop", "algoStatus": "NEW"})

        client = BinanceSignedClient("test-key", "test-secret", opener=opener)
        placed = client.place_algo_order(
            {
                "symbol": "BTCUSDT",
                "side": "SELL",
                "type": "STOP_MARKET",
                "triggerPrice": "99",
                "clientAlgoId": "lime_stop",
                "closePosition": "true",
            }
        )
        self.assertEqual(placed["algoId"], 7)
        post = next(item for item in seen if urlsplit(item.full_url).path.endswith("/algoOrder") and item.method == "POST")
        body = dict(parse_qsl(post.data.decode("utf-8")))
        self.assertEqual(body["algoType"], "CONDITIONAL")
        self.assertEqual(body["clientAlgoId"], "lime_stop")
        self.assertEqual(body["triggerPrice"], "99")
        opened = client.get_open_algo_orders("BTCUSDT")
        self.assertEqual(opened[0]["clientAlgoId"], "lime_stop")
        queried = client.get_algo_order("BTCUSDT", client_algo_id="lime_stop")
        query_request = next(
            item for item in seen
            if urlsplit(item.full_url).path.endswith("/algoOrder") and item.method == "GET"
        )
        self.assertNotIn("symbol", dict(parse_qsl(urlsplit(query_request.full_url).query)))
        self.assertEqual(queried["algoStatus"], "NEW")

    def test_signed_payload_omits_optional_none_values(self):
        seen = []

        def opener(request, timeout):
            seen.append(request)
            path = urlsplit(request.full_url).path
            if path.endswith("/time"):
                return FakeResponse({"serverTime": 1_700_000_000_000})
            return FakeResponse([])

        client = BinanceSignedClient("test-key", "test-secret", opener=opener)
        client.get_income(limit=10)
        query = dict(parse_qsl(urlsplit(seen[-1].full_url).query))
        self.assertNotIn("startTime", query)
        self.assertNotIn("endTime", query)

    def test_mutation_network_error_before_send_fails_closed(self):
        calls = []

        def opener(request, timeout):
            calls.append(request.method)
            raise URLError("offline")

        client = BinanceSignedClient("test-key", "test-secret", opener=opener, max_retries=3)
        with self.assertRaises(BinanceAPIError):
            client.place_order({"symbol": "BTCUSDT", "side": "BUY", "type": "MARKET", "quantity": "1"})
        self.assertEqual(calls.count("POST"), 0)

    def test_timeout_error_code_is_unknown_execution(self):
        def opener(request, timeout):
            if request.full_url.endswith("/time"):
                return FakeResponse({"serverTime": 1_700_000_000_000})
            return FakeResponse({"code": -1007, "msg": "TIMEOUT"})

        client = BinanceSignedClient("test-key", "test-secret", opener=opener)
        with self.assertRaises(UnknownExecutionError):
            client.place_order({"symbol": "BTCUSDT", "side": "BUY", "type": "MARKET", "quantity": "1"})


class RiskAndExecutionTests(unittest.TestCase):
    def test_live_requires_out_of_band_confirmation(self):
        policy = ExecutionPolicy(False, True, "mainnet")
        old = os.environ.pop("LIME_BINANCE_LIVE_CONFIRM", None)
        try:
            self.assertFalse(policy.live_armed)
            os.environ["LIME_BINANCE_LIVE_CONFIRM"] = "I_UNDERSTAND_LIVE_TRADING"
            self.assertTrue(policy.live_armed)
        finally:
            if old is None:
                os.environ.pop("LIME_BINANCE_LIVE_CONFIRM", None)
            else:
                os.environ["LIME_BINANCE_LIVE_CONFIRM"] = old

    def _config(self, root: Path):
        return config_from_mapping(
            {"dryRun": True, "symbols": ["BTCUSDT"], "stateFile": "state.json", "logDir": "logs", "dataDir": "data"},
            config_path=root / "config.json",
            project_dir=root,
        )

    def test_risk_sizes_position_and_dry_run_never_calls_client(self):
        with tempfile.TemporaryDirectory() as directory:
            config = self._config(Path(directory))
            account = AccountSnapshot(
                "now", 1000.0, 1000.0, 800.0, 0.0, 50.0, 100.0, 5.0, 0.0, 0.0, 0.0
            )
            rules = SymbolRules("BTCUSDT", "TRADING", "BTC", "USDT", Decimal("0.1"), Decimal("0.001"), Decimal("0.001"), Decimal("100"), Decimal("5"), 125)
            signal = Signal("BTCUSDT", "LONG", 0.8, "test")
            decision = RiskEngine(config).evaluate_entry(
                signal,
                account=account,
                positions=(),
                rules=rules,
                current_price=Decimal("100"),
                safe_mode=False,
                reconciliation_freeze=False,
            )
            self.assertTrue(decision.allowed)
            self.assertGreater(decision.quantity, 0)
            intent = OrderIntent("BTCUSDT", "LONG", decision.quantity, Decimal("100"), decision.stop_price, decision.take_profit_price, "cycle")
            executor = OrderExecutor(None, ExecutionPolicy(True, False, "mainnet"))
            plan = executor.submit_protected_entry(intent, rules=rules)
            self.assertFalse(plan["submitted"])

    def test_trailing_protection_uses_algo_client_id(self):
        intent = OrderIntent(
            "BTCUSDT",
            "LONG",
            Decimal("1"),
            Decimal("100"),
            Decimal("98"),
            Decimal("104"),
            "cycle",
        )
        executor = OrderExecutor(
            None,
            ExecutionPolicy(True, False, "mainnet"),
            enable_trailing_stop=True,
            trailing_callback_rate_pct=1.0,
        )
        params = executor._trailing_params(intent, None)
        self.assertEqual(params["algoType"], "CONDITIONAL")
        self.assertEqual(params["type"], "TRAILING_STOP_MARKET")
        self.assertEqual(params["clientAlgoId"], intent.trailing_client_id())
        self.assertNotIn("newClientOrderId", params)

    def test_risk_does_not_block_reentry_for_daily_symbol_loss(self):
        with tempfile.TemporaryDirectory() as directory:
            config = self._config(Path(directory))
            account = AccountSnapshot(
                "now",
                1000.0,
                1000.0,
                800.0,
                0.0,
                50.0,
                100.0,
                5.0,
                0.0,
                0.0,
                0.0,
                daily_realized_pnl_by_symbol={"BTCUSDT": -31.0},
            )
            rules = SymbolRules(
                "BTCUSDT", "TRADING", "BTC", "USDT", Decimal("0.1"), Decimal("0.001"),
                Decimal("0.001"), Decimal("100"), Decimal("5"), 125,
            )
            decision = RiskEngine(config).evaluate_entry(
                Signal("BTCUSDT", "LONG", 0.8, "test"),
                account=account,
                positions=(),
                rules=rules,
                current_price=Decimal("100"),
                safe_mode=False,
                reconciliation_freeze=False,
            )
            self.assertTrue(decision.allowed)
            self.assertNotIn("该交易对当日亏损达到上限", decision.reasons)

    def test_risk_uses_atr_distance_and_resizes_loss_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            config = self._config(Path(directory))
            account = AccountSnapshot(
                "now", 1000.0, 1000.0, 800.0, 0.0, 50.0, 100.0, 5.0, 0.0, 0.0, 0.0
            )
            rules = SymbolRules(
                "BTCUSDT", "TRADING", "BTC", "USDT", Decimal("0.1"), Decimal("0.001"),
                Decimal("0.001"), Decimal("100"), Decimal("5"), 125,
            )
            signal = Signal("BTCUSDT", "LONG", 0.8, "test")
            decision = RiskEngine(config).evaluate_entry(
                signal,
                account=account,
                positions=(),
                rules=rules,
                current_price=Decimal("100"),
                safe_mode=False,
                reconciliation_freeze=False,
                market_indicators={"15m": {"atrPct": 2.0}},
            )
            self.assertTrue(decision.allowed)
            self.assertEqual(decision.exit_model, "atr:15m")
            self.assertAlmostEqual(decision.stop_loss_pct, 0.03)
            self.assertAlmostEqual(decision.take_profit_pct, 0.06)
            self.assertLess(float(decision.notional), 200.0)
            tightened = RiskEngine(config).evaluate_entry(
                signal,
                account=account,
                positions=(),
                rules=rules,
                current_price=Decimal("100"),
                safe_mode=False,
                reconciliation_freeze=False,
                market_indicators={"15m": {"atrPct": 2.0}},
                atr_stop_multiplier=0.5,
            )
            self.assertAlmostEqual(tightened.stop_loss_pct, 0.01)
            self.assertAlmostEqual(tightened.take_profit_pct, 0.02)
            low_volatility = RiskEngine(config).evaluate_entry(
                signal,
                account=account,
                positions=(),
                rules=rules,
                current_price=Decimal("100"),
                safe_mode=False,
                reconciliation_freeze=False,
                market_indicators={"15m": {"atrPct": 0.2}},
            )
            self.assertAlmostEqual(low_volatility.stop_loss_pct, 0.003)
            self.assertAlmostEqual(low_volatility.take_profit_pct, 0.006)
            split = RiskEngine(config).evaluate_entry(
                signal,
                account=account,
                positions=(),
                rules=rules,
                current_price=Decimal("100"),
                safe_mode=False,
                reconciliation_freeze=False,
                market_indicators={"15m": {"atrPct": 2.0}},
                allocation_scale=0.5,
            )
            self.assertAlmostEqual(split.allocation_scale, 0.5)
            self.assertLess(split.max_loss_amount, decision.max_loss_amount)

    def test_atr_breakout_refuses_fixed_exit_fallback_when_atr_is_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "symbols": ["BTCUSDT"],
                    "adaptiveStopsEnabled": True,
                    "atrBreakoutEnabled": True,
                    "stateFile": "state.json",
                    "logDir": "logs",
                    "dataDir": "data",
                },
                config_path=Path(directory) / "config.json",
                project_dir=Path(directory),
            )
            account = AccountSnapshot(
                "now", 1000.0, 1000.0, 800.0, 0.0, 50.0, 100.0, 5.0, 0.0, 0.0, 0.0
            )
            rules = SymbolRules(
                "BTCUSDT", "TRADING", "BTC", "USDT", Decimal("0.1"), Decimal("0.001"),
                Decimal("0.001"), Decimal("100"), Decimal("5"), 125,
            )
            decision = RiskEngine(config).evaluate_entry(
                Signal("BTCUSDT", "LONG", 0.8, "test"),
                account=account,
                positions=(),
                rules=rules,
                current_price=Decimal("100"),
                safe_mode=False,
                reconciliation_freeze=False,
                market_indicators={"15m": {"atrPct": None}},
            )
            self.assertFalse(decision.allowed)
            self.assertEqual(decision.exit_model, "atr_unavailable")
            self.assertIn("ATR波动率不可用，拒绝使用固定止损/止盈", decision.reasons)

    def test_risk_rejects_candidate_below_configured_minimum_notional(self):
        with tempfile.TemporaryDirectory() as directory:
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "symbols": ["BTCUSDT"],
                    "stateFile": "state.json",
                    "logDir": "logs",
                    "dataDir": "data",
                    "minEntryNotional": 50,
                },
                config_path=Path(directory) / "config.json",
                project_dir=Path(directory),
            )
            account = AccountSnapshot(
                "now", 64.0, 64.0, 60.0, 0.0, 0.5, 64.0, 0.0, 0.0, 0.0, 0.0
            )
            rules = SymbolRules(
                "BTCUSDT", "TRADING", "BTC", "USDT", Decimal("0.1"), Decimal("0.001"),
                Decimal("0.001"), Decimal("100"), Decimal("5"), 125,
            )
            decision = RiskEngine(config).evaluate_entry(
                Signal("BTCUSDT", "LONG", 0.8, "test"),
                account=account,
                positions=(),
                rules=rules,
                current_price=Decimal("100"),
                safe_mode=False,
                reconciliation_freeze=False,
            )
            self.assertFalse(decision.allowed)
            self.assertEqual(decision.quantity, Decimal("0"))
            self.assertTrue(any("最低单笔名义价值" in reason for reason in decision.reasons))

    def test_risk_counts_same_cycle_reserved_positions(self):
        with tempfile.TemporaryDirectory() as directory:
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "symbols": ["BTCUSDT"],
                    "maxConcurrentPositions": 1,
                    "minEntryNotional": 5,
                    "stateFile": "state.json",
                    "logDir": "logs",
                    "dataDir": "data",
                },
                config_path=Path(directory) / "config.json",
                project_dir=Path(directory),
            )
            account = AccountSnapshot(
                "now", 1000.0, 1000.0, 800.0, 0.0, 50.0, 100.0, 5.0, 0.0, 0.0, 0.0
            )
            rules = SymbolRules(
                "BTCUSDT", "TRADING", "BTC", "USDT", Decimal("0.1"), Decimal("0.001"),
                Decimal("0.001"), Decimal("100"), Decimal("5"), 125,
            )
            decision = RiskEngine(config).evaluate_entry(
                Signal("BTCUSDT", "LONG", 0.8, "test"),
                account=account,
                positions=(),
                rules=rules,
                current_price=Decimal("100"),
                safe_mode=False,
                reconciliation_freeze=False,
                reserved_position_count=1,
                reserved_symbols={"ETHUSDT"},
            )
            self.assertFalse(decision.allowed)
            self.assertIn("已达到最大同时持仓数", decision.reasons)

    def test_zero_position_limit_allows_count_but_keeps_other_gates(self):
        with tempfile.TemporaryDirectory() as directory:
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "symbols": ["BTCUSDT"],
                    "maxConcurrentPositions": 0,
                    "minEntryNotional": 5,
                    "maxEntryNotional": 60,
                    "stateFile": "state.json",
                    "logDir": "logs",
                    "dataDir": "data",
                },
                config_path=Path(directory) / "config.json",
                project_dir=Path(directory),
            )
            account = AccountSnapshot(
                "now", 1000.0, 1000.0, 900.0, 0.0, 10.0, 100.0, 1.0, 0.0, 0.0, 0.0
            )
            rules = SymbolRules(
                "BTCUSDT", "TRADING", "BTC", "USDT", Decimal("0.1"), Decimal("0.001"),
                Decimal("0.001"), Decimal("100"), Decimal("5"), 125,
            )
            positions = tuple(
                PositionSnapshot(
                    f"ALT{index}USDT", 1.0, 100.0, 100.0, 0.0, None, 10,
                    "cross", False, "BOTH", 100.0, None,
                )
                for index in range(20)
            )
            decision = RiskEngine(config).evaluate_entry(
                Signal("BTCUSDT", "LONG", 0.8, "test"),
                account=account,
                positions=positions,
                rules=rules,
                current_price=Decimal("100"),
                safe_mode=False,
                reconciliation_freeze=False,
            )
            self.assertTrue(decision.allowed)
            self.assertNotIn("已达到最大同时持仓数", decision.reasons)

    def test_margin_ratio_only_sizing_honors_30_to_60_floor_and_ceiling(self):
        with tempfile.TemporaryDirectory() as directory:
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "symbols": ["BTCUSDT"],
                    "marginRatioOnlySizing": True,
                    "minEntryNotional": 30,
                    "maxEntryNotional": 60,
                    "stateFile": "state.json",
                    "logDir": "logs",
                    "dataDir": "data",
                },
                config_path=Path(directory) / "config.json",
                project_dir=Path(directory),
            )
            account = AccountSnapshot(
                "now", 64.0, 64.0, 54.0, 0.0, 3.0, 12.0, 5.0, 0.0, 0.0, 0.0
            )
            rules = SymbolRules(
                "BTCUSDT", "TRADING", "BTC", "USDT", Decimal("0.1"), Decimal("0.001"),
                Decimal("0.001"), Decimal("100"), Decimal("5"), 125,
            )
            decision = RiskEngine(config).evaluate_entry(
                Signal("BTCUSDT", "LONG", 0.8, "test"),
                account=account,
                positions=(),
                rules=rules,
                current_price=Decimal("100"),
                safe_mode=False,
                reconciliation_freeze=False,
                market_indicators={"15m": {"atrPct": 0.5}},
            )
            self.assertTrue(decision.allowed)
            self.assertEqual(decision.sizing_model, "margin_ratio_only")
            self.assertGreaterEqual(decision.notional, Decimal("30"))
            self.assertLessEqual(decision.notional, Decimal("60"))

            crowded = RiskEngine(config).evaluate_entry(
                Signal("BTCUSDT", "LONG", 0.8, "test"),
                account=account,
                positions=(),
                rules=rules,
                current_price=Decimal("100"),
                safe_mode=False,
                reconciliation_freeze=False,
                allocation_scale=0.1,
                market_indicators={"15m": {"atrPct": 0.5}},
            )
            self.assertTrue(crowded.allowed)
            self.assertGreaterEqual(crowded.notional, Decimal("30"))

            # At roughly 14% margin ratio the linear headroom budget should
            # fund two exchange-minimum orders instead of leaving the second
            # opportunity below 30 USDT merely because the signal-count share
            # is conservative.
            headroom_account = AccountSnapshot(
                "now", 55.0, 56.0, 30.69, 0.0, 8.0, 0.0, 14.18, 0.0, 0.0, 0.0
            )
            first_headroom = RiskEngine(config).evaluate_entry(
                Signal("BTCUSDT", "LONG", 0.8, "test"),
                account=headroom_account,
                positions=(),
                rules=rules,
                current_price=Decimal("100"),
                safe_mode=False,
                reconciliation_freeze=False,
                allocation_scale=0.1,
                market_indicators={"15m": {"atrPct": 0.27}},
            )
            self.assertTrue(first_headroom.allowed)
            reserved = first_headroom.notional
            second = RiskEngine(config).evaluate_entry(
                Signal("ETHUSDT", "LONG", 0.8, "test"),
                account=headroom_account,
                positions=(),
                rules=rules,
                current_price=Decimal("100"),
                safe_mode=False,
                reconciliation_freeze=False,
                allocation_scale=0.1,
                reserved_notional=reserved,
                market_indicators={"15m": {"atrPct": 0.27}},
            )
            self.assertTrue(second.allowed)
            self.assertGreaterEqual(second.notional, Decimal("30"))

            # Just below the 18% latch, the tapered cycle budget may be below
            # Binance's 30-USDT minimum even though the account has enough
            # uncapped available margin for one order.  The first minimum
            # order must remain possible; the next authoritative cycle then
            # decides whether the margin latch has stopped further entries.
            near_cutoff = AccountSnapshot(
                "now", 55.0, 56.0, 29.0, 0.0, 9.1, 0.0, 16.3, 0.0, 0.0, 0.0
            )
            near_cutoff_decision = RiskEngine(config).evaluate_entry(
                Signal("BTCUSDT", "LONG", 0.8, "test"),
                account=near_cutoff,
                positions=(),
                rules=rules,
                current_price=Decimal("100"),
                safe_mode=False,
                reconciliation_freeze=False,
                allocation_scale=0.1,
                market_indicators={"15m": {"atrPct": 0.27}},
            )
            self.assertTrue(near_cutoff_decision.allowed)
            self.assertGreaterEqual(near_cutoff_decision.notional, Decimal("30"))

    def test_margin_ratio_only_sizing_ignores_equity_loss_ceiling(self):
        with tempfile.TemporaryDirectory() as directory:
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "symbols": ["BTCUSDT"],
                    "marginRatioOnlySizing": True,
                    "minEntryNotional": 30,
                    "maxEntryNotional": 60,
                    "maxLossPerTradePct": 0.005,
                },
                config_path=Path(directory) / "config.json",
                project_dir=Path(directory),
            )
            account = AccountSnapshot(
                "now", 100.0, 100.0, 100.0, 0.0, 1.0, 10.0, 5.0, 0.0, 0.0, 0.0
            )
            rules = SymbolRules(
                "BTCUSDT", "TRADING", "BTC", "USDT", Decimal("0.1"), Decimal("0.001"),
                Decimal("0.001"), Decimal("100"), Decimal("5"), 125,
            )
            decision = RiskEngine(config).evaluate_entry(
                Signal("BTCUSDT", "LONG", 0.8, "test"),
                account=account,
                positions=(),
                rules=rules,
                current_price=Decimal("100"),
                safe_mode=False,
                reconciliation_freeze=False,
                market_indicators={"15m": {"atrPct": 10.0}},
            )
            self.assertTrue(decision.allowed)
            self.assertGreaterEqual(decision.notional, Decimal("30"))
            self.assertLessEqual(decision.notional, Decimal("60"))
            self.assertGreater(decision.max_loss_amount, Decimal("0"))

    def test_margin_only_minimum_survives_low_price_quantity_rounding(self):
        with tempfile.TemporaryDirectory() as directory:
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "symbols": ["1000BONKUSDT"],
                    "marginRatioOnlySizing": True,
                    "minEntryNotional": 30,
                    "maxEntryNotional": 60,
                },
                config_path=Path(directory) / "config.json",
                project_dir=Path(directory),
            )
            account = AccountSnapshot(
                "now", 100.0, 100.0, 90.0, -40.0, 1.0, 10.0, 5.0, -40.0, 0.0, 0.0
            )
            rules = SymbolRules(
                "1000BONKUSDT", "TRADING", "1000BONK", "USDT", Decimal("0.000001"),
                Decimal("1"), Decimal("1"), Decimal("40000000"), Decimal("5"), 125,
            )
            decision = RiskEngine(config).evaluate_entry(
                Signal("1000BONKUSDT", "SHORT", 0.8, "test"),
                account=account,
                positions=(),
                rules=rules,
                current_price=Decimal("0.002343"),
                safe_mode=False,
                reconciliation_freeze=False,
                allocation_scale=0.1,
            )
            self.assertTrue(decision.allowed)
            self.assertGreaterEqual(decision.notional, Decimal("30"))

    def test_scaled_cycle_budget_can_fund_multiple_candidates(self):
        with tempfile.TemporaryDirectory() as directory:
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "symbols": ["BTCUSDT"],
                    "marginRatioOnlySizing": True,
                    "minEntryNotional": 30,
                    "maxEntryNotional": 60,
                },
                config_path=Path(directory) / "config.json",
                project_dir=Path(directory),
            )
            account = AccountSnapshot(
                "now", 64.0, 64.0, 54.0, 0.0, 3.0, 12.0, 5.0, 0.0, 0.0, 0.0
            )
            rules = SymbolRules(
                "BTCUSDT", "TRADING", "BTC", "USDT", Decimal("0.1"), Decimal("0.001"),
                Decimal("0.001"), Decimal("100"), Decimal("5"), 125,
            )
            engine = RiskEngine(config)
            first = engine.evaluate_entry(
                Signal("BTCUSDT", "LONG", 0.8, "test"),
                account=account,
                positions=(),
                rules=rules,
                current_price=Decimal("100"),
                safe_mode=False,
                reconciliation_freeze=False,
                allocation_scale=0.5,
                market_indicators={"15m": {"atrPct": 0.5}},
            )
            second = engine.evaluate_entry(
                Signal("ETHUSDT", "LONG", 0.8, "test"),
                account=account,
                positions=(),
                rules=rules,
                current_price=Decimal("100"),
                safe_mode=False,
                reconciliation_freeze=False,
                allocation_scale=0.5,
                reserved_notional=first.notional,
                market_indicators={"15m": {"atrPct": 0.5}},
            )
            self.assertTrue(first.allowed)
            self.assertTrue(second.allowed)
            self.assertGreaterEqual(second.notional, Decimal("30"))

    def test_margin_only_sizing_uses_margin_not_equity_loss_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "symbols": ["BTCUSDT"],
                    "marginRatioOnlySizing": True,
                    "minEntryNotional": 30,
                    "maxEntryNotional": 60,
                },
                config_path=Path(directory) / "config.json",
                project_dir=Path(directory),
            )
            account = AccountSnapshot(
                "now", 64.0, 64.0, 54.0, -40.0, 3.0, 12.0, 5.0, -40.0, 0.0, 0.0
            )
            rules = SymbolRules(
                "BTCUSDT", "TRADING", "BTC", "USDT", Decimal("0.1"), Decimal("0.001"),
                Decimal("0.001"), Decimal("100"), Decimal("5"), 125,
            )
            engine = RiskEngine(config)
            kwargs = {
                "account": account,
                "positions": (),
                "rules": rules,
                "current_price": Decimal("100"),
                "safe_mode": False,
                "reconciliation_freeze": False,
                "market_indicators": {"15m": {"atrPct": 0.5}},
                "allocation_scale": 1.0,
                "peak_equity": 1000.0,
            }
            first = engine.evaluate_entry(Signal("BTCUSDT", "LONG", 0.8, "test"), **kwargs)
            second = engine.evaluate_entry(
                Signal("ETHUSDT", "LONG", 0.8, "test"),
                reserved_loss=first.notional * Decimal(str(first.stop_loss_pct)),
                **kwargs,
            )
            third_reserved = first.notional * Decimal(str(first.stop_loss_pct)) + second.notional * Decimal(str(second.stop_loss_pct))
            third = engine.evaluate_entry(
                Signal("XRPUSDT", "LONG", 0.8, "test"),
                reserved_loss=third_reserved,
                **kwargs,
            )
            self.assertTrue(first.allowed)
            self.assertTrue(second.allowed)
            self.assertTrue(third.allowed)
            self.assertGreaterEqual(first.notional, Decimal("30"))
            self.assertGreaterEqual(second.notional, Decimal("30"))
            self.assertGreaterEqual(third.notional, Decimal("30"))
            self.assertNotIn("累计回撤达到上限", first.reasons)

    def test_margin_latch_resumes_strictly_below_equal_cutoff(self):
        latch = RiskLatch()
        self.assertTrue(latch.update(18.0, cutoff=18.0, resume=18.0))
        self.assertTrue(latch.update(18.0, cutoff=18.0, resume=18.0))
        self.assertFalse(latch.update(17.999, cutoff=18.0, resume=18.0))

    def test_live_executor_places_entry_stop_and_take_profit_in_order(self):
        class FakeOrderClient:
            def __init__(self):
                self.calls = []

            def place_order(self, params):
                self.calls.append(params)
                return {"status": "FILLED", "executedQty": params.get("quantity", "1"), "clientOrderId": params.get("newClientOrderId")}

            def place_algo_order(self, params):
                self.calls.append(params)
                return {"algoStatus": "NEW", "algoId": len(self.calls), "clientAlgoId": params["clientAlgoId"]}

            def get_order(self, symbol, **kwargs):
                return {"status": "FILLED", "executedQty": "1"}

            def cancel_all_open_orders(self, symbol):
                self.calls.append({"cancelAll": symbol})
                return {"code": 200}

        old = os.environ.get("LIME_BINANCE_LIVE_CONFIRM")
        os.environ["LIME_BINANCE_LIVE_CONFIRM"] = "I_UNDERSTAND_LIVE_TRADING"
        try:
            client = FakeOrderClient()
            executor = OrderExecutor(client, ExecutionPolicy(False, True, "mainnet"), enable_take_profit=True)
            intent = OrderIntent("BTCUSDT", "LONG", Decimal("1"), Decimal("100"), Decimal("99"), Decimal("102"), "cycle")
            result = executor.submit_protected_entry(intent)
            self.assertTrue(result["protected"])
            self.assertEqual([item["type"] for item in client.calls[:3]], ["MARKET", "STOP_MARKET", "TAKE_PROFIT_MARKET"])
        finally:
            if old is None:
                os.environ.pop("LIME_BINANCE_LIVE_CONFIRM", None)
            else:
                os.environ["LIME_BINANCE_LIVE_CONFIRM"] = old

    def test_live_executor_retries_transient_order_not_found_after_timeout(self):
        class DelayedOrderClient:
            def __init__(self):
                self.lookup_count = 0
                self.calls = []

            def place_order(self, params):
                raise UnknownExecutionError("timeout after exchange acceptance")

            def get_order(self, symbol, **kwargs):
                self.lookup_count += 1
                if self.lookup_count < 3:
                    raise BinanceAPIError("order propagation lag", code=-2013)
                return {"status": "FILLED", "executedQty": "1", "clientOrderId": kwargs.get("client_order_id")}

            def place_algo_order(self, params):
                self.calls.append(params)
                return {"algoStatus": "NEW", "algoId": len(self.calls), "clientAlgoId": params["clientAlgoId"]}

        old = os.environ.get("LIME_BINANCE_LIVE_CONFIRM")
        os.environ["LIME_BINANCE_LIVE_CONFIRM"] = "I_UNDERSTAND_LIVE_TRADING"
        try:
            client = DelayedOrderClient()
            executor = OrderExecutor(client, ExecutionPolicy(False, True, "mainnet"), enable_take_profit=False)
            intent = OrderIntent("BTCUSDT", "LONG", Decimal("1"), Decimal("100"), Decimal("99"), Decimal("102"), "cycle")
            result = executor.submit_protected_entry(intent)
            self.assertTrue(result["protected"])
            self.assertEqual(client.lookup_count, 3)
        finally:
            if old is None:
                os.environ.pop("LIME_BINANCE_LIVE_CONFIRM", None)
            else:
                os.environ["LIME_BINANCE_LIVE_CONFIRM"] = old

    def test_live_executor_recovers_plain_order_not_found_from_market_entry(self):
        """A plain -2013 from POST /order must not cause a duplicate entry."""

        class PlainNotFoundEntryClient:
            def __init__(self):
                self.lookup_count = 0
                self.place_count = 0
                self.protection_calls = []

            def place_order(self, params):
                self.place_count += 1
                raise BinanceAPIError("order propagation lag", code=-2013)

            def get_order(self, symbol, **kwargs):
                self.lookup_count += 1
                if self.lookup_count < 2:
                    raise BinanceAPIError("order propagation lag", code=-2013)
                return {
                    "status": "FILLED",
                    "executedQty": "1",
                    "clientOrderId": kwargs.get("client_order_id"),
                }

            def place_algo_order(self, params):
                self.protection_calls.append(params)
                return {
                    "algoStatus": "NEW",
                    "algoId": len(self.protection_calls),
                    "clientAlgoId": params["clientAlgoId"],
                }

        old = os.environ.get("LIME_BINANCE_LIVE_CONFIRM")
        os.environ["LIME_BINANCE_LIVE_CONFIRM"] = "I_UNDERSTAND_LIVE_TRADING"
        try:
            client = PlainNotFoundEntryClient()
            executor = OrderExecutor(client, ExecutionPolicy(False, True, "mainnet"), enable_take_profit=False)
            intent = OrderIntent(
                "BTCUSDT",
                "LONG",
                Decimal("1"),
                Decimal("100"),
                Decimal("99"),
                Decimal("102"),
                "cycle",
            )
            result = executor.submit_protected_entry(intent)
            self.assertTrue(result["protected"])
            self.assertEqual(client.place_count, 1)
            self.assertEqual(client.lookup_count, 2)
            self.assertEqual(len(client.protection_calls), 1)
        finally:
            if old is None:
                os.environ.pop("LIME_BINANCE_LIVE_CONFIRM", None)
            else:
                os.environ["LIME_BINANCE_LIVE_CONFIRM"] = old

    def test_live_executor_can_repair_take_profit_order(self):
        class FakeTakeProfitClient:
            def __init__(self):
                self.params = None

            def place_algo_order(self, params):
                self.params = params
                return {"algoStatus": "NEW", "algoId": 1, "clientAlgoId": params["clientAlgoId"]}

        old = os.environ.get("LIME_BINANCE_LIVE_CONFIRM")
        os.environ["LIME_BINANCE_LIVE_CONFIRM"] = "I_UNDERSTAND_LIVE_TRADING"
        try:
            client = FakeTakeProfitClient()
            executor = OrderExecutor(client, ExecutionPolicy(False, True, "mainnet"))
            intent = OrderIntent("BTCUSDT", "LONG", Decimal("1"), Decimal("100"), Decimal("99"), Decimal("102"), "cycle")
            result = executor.ensure_protective_take_profit(intent)
            self.assertEqual(result["status"], "NEW")
            self.assertEqual(client.params["type"], "TAKE_PROFIT_MARKET")
            self.assertEqual(client.params["triggerPrice"], "102")
            self.assertEqual(client.params["clientAlgoId"], intent.take_profit_client_id())
        finally:
            if old is None:
                os.environ.pop("LIME_BINANCE_LIVE_CONFIRM", None)
            else:
                os.environ["LIME_BINANCE_LIVE_CONFIRM"] = old

    def test_pending_entry_is_not_marked_protected(self):
        class PendingClient:
            def place_order(self, params):
                return {"status": "NEW", "executedQty": "0", "clientOrderId": params["newClientOrderId"]}

        old = os.environ.get("LIME_BINANCE_LIVE_CONFIRM")
        os.environ["LIME_BINANCE_LIVE_CONFIRM"] = "I_UNDERSTAND_LIVE_TRADING"
        try:
            executor = OrderExecutor(PendingClient(), ExecutionPolicy(False, True, "mainnet"), enable_take_profit=False)
            intent = OrderIntent("BTCUSDT", "LONG", Decimal("1"), Decimal("100"), Decimal("99"), Decimal("102"), "cycle")
            result = executor.submit_protected_entry(intent)
            self.assertTrue(result["submitted"])
            self.assertFalse(result["protected"])
            self.assertNotIn("STOP_MARKET", result)
        finally:
            if old is None:
                os.environ.pop("LIME_BINANCE_LIVE_CONFIRM", None)
            else:
                os.environ["LIME_BINANCE_LIVE_CONFIRM"] = old

    def test_filled_entry_with_stop_failure_is_persistable_unprotected_state(self):
        class StopFailureClient:
            def __init__(self):
                self.calls = []

            def place_order(self, params):
                self.calls.append(params)
                if params["type"] == "MARKET":
                    return {"status": "FILLED", "executedQty": "1", "clientOrderId": params["newClientOrderId"]}
                raise AssertionError("conditional orders must use the Algo API")

            def place_algo_order(self, params):
                self.calls.append(params)
                raise RuntimeError("stop rejected")

        old = os.environ.get("LIME_BINANCE_LIVE_CONFIRM")
        os.environ["LIME_BINANCE_LIVE_CONFIRM"] = "I_UNDERSTAND_LIVE_TRADING"
        try:
            client = StopFailureClient()
            executor = OrderExecutor(client, ExecutionPolicy(False, True, "mainnet"), enable_take_profit=False)
            intent = OrderIntent("BTCUSDT", "LONG", Decimal("1"), Decimal("100"), Decimal("99"), Decimal("102"), "cycle")
            result = executor.submit_protected_entry(intent)
            self.assertTrue(result["submitted"])
            self.assertFalse(result["protected"])
            self.assertEqual(result["status"], "unprotected")
            self.assertIn("entry", result)
        finally:
            if old is None:
                os.environ.pop("LIME_BINANCE_LIVE_CONFIRM", None)
            else:
                os.environ["LIME_BINANCE_LIVE_CONFIRM"] = old

    def test_hedge_mode_close_omits_reduce_only(self):
        class CloseClient:
            def __init__(self):
                self.params = None

            def place_order(self, params):
                self.params = params
                return {"status": "FILLED", "executedQty": params["quantity"]}

            def cancel_all_open_orders(self, symbol):
                return {"code": 200}

        old = os.environ.get("LIME_BINANCE_LIVE_CONFIRM")
        os.environ["LIME_BINANCE_LIVE_CONFIRM"] = "I_UNDERSTAND_LIVE_TRADING"
        try:
            client = CloseClient()
            executor = OrderExecutor(client, ExecutionPolicy(False, True, "mainnet"))
            position = PositionSnapshot("BTCUSDT", 1.0, 100.0, 101.0, 1.0, None, 10, "cross", False, "LONG", 101.0, None)
            executor.close_position(position, cycle_id="cycle")
            self.assertEqual(client.params.get("positionSide"), "LONG")
            self.assertNotIn("reduceOnly", client.params)
        finally:
            if old is None:
                os.environ.pop("LIME_BINANCE_LIVE_CONFIRM", None)
            else:
                os.environ["LIME_BINANCE_LIVE_CONFIRM"] = old

    def test_close_records_per_order_trade_audit_without_affecting_execution(self):
        class CloseAuditClient:
            def place_order(self, params):
                return {
                    "status": "FILLED",
                    "orderId": 321,
                    "executedQty": params["quantity"],
                    "clientOrderId": params["newClientOrderId"],
                }

            def cancel_all_open_orders(self, symbol):
                return {"code": 200}

            def get_user_trades(self, symbol, *, limit=100):
                self.symbol = symbol
                self.limit = limit
                return [
                    {
                        "orderId": 321,
                        "tradeId": 1,
                        "price": "101",
                        "qty": "0.5",
                        "realizedPnl": "0.7",
                        "commission": "0.02",
                        "commissionAsset": "USDT",
                    },
                    {
                        "orderId": 321,
                        "tradeId": 2,
                        "price": "102",
                        "qty": "0.5",
                        "realizedPnl": "0.8",
                        "commission": "0.02",
                        "commissionAsset": "USDT",
                    },
                ]

        old = os.environ.get("LIME_BINANCE_LIVE_CONFIRM")
        os.environ["LIME_BINANCE_LIVE_CONFIRM"] = "I_UNDERSTAND_LIVE_TRADING"
        try:
            executor = OrderExecutor(CloseAuditClient(), ExecutionPolicy(False, True, "mainnet"))
            position = PositionSnapshot(
                "BTCUSDT", 1.0, 100.0, 101.0, 1.0, None, 10, "cross", False, "BOTH", 101.0, None
            )
            result = executor.close_position(position, cycle_id="cycle")
            audit = result["tradeAudit"]
            self.assertEqual(audit["status"], "filled")
            self.assertEqual(audit["tradeCount"], 2)
            self.assertEqual(audit["executedQty"], "1")
            self.assertEqual(audit["averagePrice"], "101.5")
            self.assertEqual(audit["realizedPnl"], "1.5")
            self.assertEqual(audit["netTradePnlExcludingFunding"], "1.46")
        finally:
            if old is None:
                os.environ.pop("LIME_BINANCE_LIVE_CONFIRM", None)
            else:
                os.environ["LIME_BINANCE_LIVE_CONFIRM"] = old

    def test_reduce_only_close_race_reconciles_already_closed_position(self):
        class ReduceOnlyRaceClient:
            def place_order(self, params):
                raise BinanceAPIError("reduce-only rejected", status=400, code=-2022)

            def get_position_risk(self, symbol=None):
                return [
                    {
                        "symbol": "BTCUSDT",
                        "positionSide": "BOTH",
                        "positionAmt": "0",
                    }
                ]

        old = os.environ.get("LIME_BINANCE_LIVE_CONFIRM")
        os.environ["LIME_BINANCE_LIVE_CONFIRM"] = "I_UNDERSTAND_LIVE_TRADING"
        try:
            executor = OrderExecutor(ReduceOnlyRaceClient(), ExecutionPolicy(False, True, "mainnet"))
            position = PositionSnapshot(
                "BTCUSDT", 1.0, 100.0, 99.0, -1.0, None, 10, "cross", False, "BOTH", 99.0, None
            )
            result = executor.close_position(position, cycle_id="cycle")
            self.assertEqual(result["status"], "ALREADY_CLOSED")
            self.assertFalse(result["submitted"])
            self.assertFalse(result["positionOpen"])
        finally:
            if old is None:
                os.environ.pop("LIME_BINANCE_LIVE_CONFIRM", None)
            else:
                os.environ["LIME_BINANCE_LIVE_CONFIRM"] = old

    def test_existing_algo_protection_is_reused_after_duplicate_rejection(self):
        class ExistingProtectionClient:
            def place_algo_order(self, params):
                raise BinanceAPIError("duplicate protection", status=400, code=-4130)

            def get_open_algo_orders(self, symbol=None):
                return [
                    {
                        "symbol": "BTCUSDT",
                        "positionSide": "BOTH",
                        "side": "SELL",
                        "orderType": "STOP_MARKET",
                        "closePosition": True,
                        "algoStatus": "NEW",
                        "clientAlgoId": "existing-stop",
                        "triggerPrice": "99",
                    }
                ]

        old = os.environ.get("LIME_BINANCE_LIVE_CONFIRM")
        os.environ["LIME_BINANCE_LIVE_CONFIRM"] = "I_UNDERSTAND_LIVE_TRADING"
        try:
            executor = OrderExecutor(ExistingProtectionClient(), ExecutionPolicy(False, True, "mainnet"))
            intent = OrderIntent(
                "BTCUSDT", "LONG", Decimal("1"), Decimal("100"), Decimal("99"), Decimal("102"), "cycle"
            )
            result = executor.ensure_protective_stop(intent)
            self.assertEqual(result["status"], "NEW")
            self.assertEqual(result["order"]["clientAlgoId"], "existing-stop")
        finally:
            if old is None:
                os.environ.pop("LIME_BINANCE_LIVE_CONFIRM", None)
            else:
                os.environ["LIME_BINANCE_LIVE_CONFIRM"] = old

    def test_reconciliation_freezes_unknown_exchange_position(self):
        result = reconcile_positions(
            {"positions": {}},
            [{"symbol": "BTCUSDT", "positionAmt": "1", "entryPrice": "100", "markPrice": "101", "notional": "101", "positionSide": "BOTH"}],
            managed_symbols=("BTCUSDT",),
        )
        self.assertTrue(result.freeze_new_entries)
        self.assertEqual(result.drift[0]["type"], "exchange_position_without_local_intent")

    def test_reconciliation_freezes_unresolved_pending_entry(self):
        result = reconcile_positions(
            {"positions": {}, "pendingEntries": {"BTCUSDT:BOTH": {"entryClientOrderId": "pending"}}},
            [],
            managed_symbols=("BTCUSDT",),
        )
        self.assertTrue(result.freeze_new_entries)
        self.assertEqual(result.drift[0]["type"], "pending_entry_unresolved")

    def test_reconciliation_accepts_matching_managed_position(self):
        result = reconcile_positions(
            {
                "positions": {
                    "BTCUSDT:BOTH": {
                        "managedByBot": True,
                        "quantity": 1,
                    }
                }
            },
            [
                {
                    "symbol": "BTCUSDT",
                    "positionAmt": "1",
                    "entryPrice": "100",
                    "markPrice": "101",
                    "notional": "101",
                    "positionSide": "BOTH",
                }
            ],
            managed_symbols=("BTCUSDT",),
        )
        self.assertFalse(result.drift)
        self.assertFalse(result.freeze_new_entries)


if __name__ == "__main__":
    unittest.main()
