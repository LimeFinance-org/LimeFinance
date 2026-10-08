import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from binance_bot.autonomous import AutonomousRunner, _daily_equity_tracking, _signal_count_scale
from binance_bot.auth_client import BinanceAPIError
from binance_bot.client import PublicMarketData
from binance_bot.config import config_from_mapping
from binance_bot.ops import AlertSink, HealthFile, InstanceLock
from binance_bot.storage import AuditLogger, MarketDataStore, StateStore
from binance_bot.account import AccountSnapshot, PositionSnapshot, ReconciliationResult


def up_rows(count=40):
    return [[index * 60_000, str(100 + index), str(101 + index), str(99 + index), str(100 + index), "1", index * 60_000 + 59_999, "100", 1] for index in range(count)]


class FakePublic:
    def fetch_market_data(self, symbol, intervals, limit, *, include_extended=False):
        return PublicMarketData(
            candles={interval: up_rows(limit) for interval in intervals},
            ticker={"symbol": symbol, "lastPrice": "139", "priceChangePercent": "1"},
            premium={"markPrice": "139", "indexPrice": "139", "lastFundingRate": "0"},
            open_interest={"symbol": symbol, "openInterest": "100"},
            errors=(),
        )

    def get_exchange_info(self):
        return {
            "symbols": [
                {
                    "symbol": "BTCUSDT",
                    "status": "TRADING",
                    "contractType": "PERPETUAL",
                    "baseAsset": "BTC",
                    "quoteAsset": "USDT",
                    "marginAsset": "USDT",
                    "filters": [
                        {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                        {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001", "maxQty": "100"},
                        {"filterType": "MIN_NOTIONAL", "notional": "5"},
                    ],
                }
            ]
        }

    def get_all_tickers_24h(self):
        return [{"symbol": "BTCUSDT", "quoteVolume": "20000000"}]


class FakePrivate:
    def __init__(self):
        self.leverage_calls = []

    def get_account(self):
        return {
            "totalWalletBalance": "1000",
            "totalMarginBalance": "1000",
            "availableBalance": "900",
            "totalMaintMargin": "10",
            "totalUnrealizedProfit": "0",
        }

    def get_balance(self):
        return [{"asset": "USDT", "balance": "1000", "availableBalance": "900"}]

    def get_income(self, **kwargs):
        return []

    def get_position_risk(self):
        return []

    def get_open_orders(self):
        return []

    def get_leverage_bracket(self, symbol=None):
        self.leverage_calls.append(symbol)
        return [{"symbol": symbol or "BTCUSDT", "brackets": [{"initialLeverage": 125}]}]

    def get_position_mode(self):
        return "ONE_WAY"


class AutonomousTests(unittest.TestCase):
    @staticmethod
    def _account_with_equity(value: float) -> AccountSnapshot:
        return AccountSnapshot(
            collected_at="2026-08-16T00:00:00Z",
            total_wallet_balance=value,
            total_margin_balance=value,
            available_balance=value,
            total_unrealized_profit=0.0,
            total_maint_margin=0.0,
            total_initial_margin=0.0,
            margin_ratio_pct=0.0,
            daily_realized_pnl=0.0,
            daily_funding_fee=0.0,
            daily_commission=0.0,
        )

    def test_daily_equity_tracking_persists_baseline_and_rolls_at_utc_day(self):
        state: dict[str, object] = {}
        first_state, first = _daily_equity_tracking(
            state,
            self._account_with_equity(100.0),
            started="2026-08-16T00:01:00Z",
        )
        self.assertEqual(first["startEquity"], 100.0)
        self.assertEqual(first["returnPct"], 0.0)
        second_state, second = _daily_equity_tracking(
            {"dailyEquity": first_state},
            self._account_with_equity(125.0),
            started="2026-08-16T12:00:00Z",
        )
        self.assertEqual(second_state["startEquity"], 100.0)
        self.assertAlmostEqual(second["returnPct"], 25.0)
        rolled_state, rolled = _daily_equity_tracking(
            {"dailyEquity": second_state},
            self._account_with_equity(80.0),
            started="2026-08-17T00:00:00Z",
        )
        self.assertEqual(rolled_state["startEquity"], 80.0)
        self.assertEqual(rolled["returnPct"], 0.0)

    def test_daily_equity_tracking_migrates_to_earliest_audit_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            log_dir = Path(directory)
            path = log_dir / "cycles-2026-08-16.jsonl"
            path.write_text(
                "\n".join(
                    json.dumps(
                        {
                            "finishedAt": timestamp,
                            "account": {"equity": equity},
                        }
                    )
                    for timestamp, equity in (
                        ("2026-08-16T00:00:54Z", 50.0),
                        ("2026-08-16T02:00:00Z", 49.0),
                    )
                )
                + "\n",
                encoding="utf-8",
            )
            state, metrics = _daily_equity_tracking(
                {
                    "dailyEquity": {
                        "utcDay": "2026-08-16",
                        "startEquity": 49.0,
                        "baselineCapturedAt": "2026-08-16T02:00:00Z",
                    }
                },
                self._account_with_equity(49.5),
                started="2026-08-16T03:00:00Z",
                log_dir=log_dir,
            )
            self.assertEqual(state["startEquity"], 50.0)
            self.assertEqual(state["baselineSource"], "audit_log")
            self.assertAlmostEqual(metrics["returnPct"], -1.0)

    def test_daily_income_rows_pages_past_binance_limit(self):
        class FakeIncome:
            def __init__(self):
                self.calls = []

            def get_income(self, **kwargs):
                self.calls.append(kwargs)
                if len(self.calls) == 1:
                    base = int(kwargs["start_time_ms"])
                    return [
                        {
                            "tranId": str(index),
                            "time": base + index,
                            "symbol": "BTCUSDT",
                            "incomeType": "REALIZED_PNL",
                            "income": "0.01",
                            "asset": "USDT",
                        }
                        for index in range(1000)
                    ]
                return [
                    {
                        "tranId": "1000",
                        "time": int(self.calls[0]["start_time_ms"]) + 1_000,
                        "symbol": "BTCUSDT",
                        "incomeType": "COMMISSION",
                        "income": "-0.01",
                        "asset": "USDT",
                    }
                ]

        private = FakeIncome()
        runner = object.__new__(AutonomousRunner)
        runner.private_client = private
        rows = runner._daily_income_rows()

        self.assertEqual(len(rows), 1001)
        self.assertEqual(len(private.calls), 2)
        self.assertEqual(
            private.calls[1]["start_time_ms"],
            int(private.calls[0]["start_time_ms"]) + 1_000,
        )

    def test_signal_count_scale_increases_budget_when_opportunities_are_rare(self):
        self.assertEqual(_signal_count_scale(1, reference=2, minimum=0.1), 1.0)
        self.assertEqual(_signal_count_scale(2, reference=2, minimum=0.1), 1.0)
        self.assertEqual(_signal_count_scale(10, reference=2, minimum=0.1), 0.2)
        self.assertEqual(_signal_count_scale(100, reference=2, minimum=0.1), 0.1)

    def test_dynamic_universe_is_used_by_autonomous_cycle(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {
                    "apiKey": "key",
                    "secretKey": "secret",
                    "dryRun": True,
                    "enablePrivateReadOnly": True,
                    "collectExtendedPublicData": False,
                    "symbolUniverseMode": "ALL_USDT_PERPETUAL",
                    "universeQuoteVolumeMin": 10_000_000,
                    "universeBatchSize": 1,
                },
                config_path=root / "config.json",
                project_dir=root,
            )
            runner = AutonomousRunner(
                config,
                FakePublic(),
                FakePrivate(),
                AuditLogger(root / "logs", sensitive_values=("key", "secret")),
                MarketDataStore(root / "data", sensitive_values=("key", "secret")),
                StateStore(root / "state.json"),
            )
            record = runner.run_once()
            self.assertEqual(record["errors"], [])
            self.assertEqual(record["symbolUniverse"]["mode"], "ALL_USDT_PERPETUAL")
            self.assertEqual(record["symbolUniverse"]["eligibleCount"], 1)
            self.assertEqual(record["symbolUniverse"]["scanSymbols"], ["BTCUSDT"])
            entry_actions = [item for item in record["actions"] if item.get("type") == "entry_evaluation"]
            self.assertTrue(entry_actions)
            self.assertTrue(entry_actions[0]["risk"]["exitModel"].startswith("atr:"))

    def test_leverage_brackets_are_cached_between_cycles(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {
                    "apiKey": "key",
                    "secretKey": "secret",
                    "dryRun": True,
                    "enablePrivateReadOnly": True,
                    "collectExtendedPublicData": False,
                    "symbols": ["BTCUSDT"],
                },
                config_path=root / "config.json",
                project_dir=root,
            )
            private = FakePrivate()
            runner = AutonomousRunner(
                config,
                FakePublic(),
                private,
                AuditLogger(root / "logs", sensitive_values=("key", "secret")),
                MarketDataStore(root / "data", sensitive_values=("key", "secret")),
                StateStore(root / "state.json"),
            )
            runner.run_once()
            runner.run_once()
            self.assertEqual(private.leverage_calls, [None])

    def test_authenticated_dry_run_evaluates_but_does_not_submit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {
                    "apiKey": "key",
                    "secretKey": "secret",
                    "dryRun": True,
                    "enablePrivateReadOnly": True,
                    "collectExtendedPublicData": False,
                    "symbols": ["BTCUSDT"],
                },
                config_path=root / "config.json",
                project_dir=root,
            )
            runner = AutonomousRunner(
                config,
                FakePublic(),
                FakePrivate(),
                AuditLogger(root / "logs", sensitive_values=("key", "secret")),
                MarketDataStore(root / "data", sensitive_values=("key", "secret")),
                StateStore(root / "state.json"),
                health_file=HealthFile(root / "health.json"),
                alerts=AlertSink(root / "alerts", sensitive_values=("key", "secret")),
                lock=InstanceLock(root / "runner.lock"),
            )
            record = runner.run_once()
            self.assertEqual(record["errors"], [])
            self.assertEqual(record["account"]["equity"], 1000.0)
            self.assertTrue(record["actions"])
            self.assertFalse(any(action.get("submitted") for action in record["actions"]))
            self.assertTrue((root / "health.json").exists())

    def test_account_open_allowed_is_false_when_reconciliation_freezes_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {
                    "apiKey": "key",
                    "secretKey": "secret",
                    "dryRun": True,
                    "enablePrivateReadOnly": True,
                    "collectExtendedPublicData": False,
                    "symbols": ["BTCUSDT"],
                },
                config_path=root / "config.json",
                project_dir=root,
            )
            state_store = StateStore(root / "state.json")
            state_store.write(
                {
                    "positions": {
                        "BTCUSDT:BOTH": {
                            "managedByBot": True,
                            "symbol": "BTCUSDT",
                            "positionSide": "BOTH",
                            "quantity": 1.0,
                        }
                    }
                }
            )
            runner = AutonomousRunner(
                config,
                FakePublic(),
                FakePrivate(),
                AuditLogger(root / "logs", sensitive_values=("key", "secret")),
                MarketDataStore(root / "data", sensitive_values=("key", "secret")),
                state_store,
            )
            record = runner.run_once()
            self.assertTrue(record["positions"]["freezeNewEntries"])
            self.assertFalse(record["account"]["openAllowed"])

    def test_protected_quantity_drift_adopts_exchange_truth(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "collectExtendedPublicData": False,
                    "symbols": ["BTCUSDT"],
                },
                config_path=root / "config.json",
                project_dir=root,
            )
            runner = AutonomousRunner(
                config,
                FakePublic(),
                None,
                AuditLogger(root / "logs"),
                MarketDataStore(root / "data"),
                StateStore(root / "state.json"),
            )
            position = PositionSnapshot(
                "BTCUSDT",
                2.0,
                99.0,
                100.0,
                0.0,
                None,
                10,
                "cross",
                False,
                "LONG",
                200.0,
                None,
            )
            state = {
                "positions": {
                    "BTCUSDT:LONG": {
                        "managedByBot": True,
                        "symbol": "BTCUSDT",
                        "positionSide": "LONG",
                        "quantity": 1.0,
                        "entryPrice": 98.0,
                        "stopPrice": 97.0,
                        "takeProfitPrice": 102.0,
                        "stopClientOrderId": "lime_protect_BTCUSDT_cycle_s",
                        "takeProfitClientOrderId": "lime_takeprofit_BTCUSDT_cycle_t",
                    }
                }
            }
            reconciliation = ReconciliationResult(
                (position,),
                (
                    {
                        "type": "quantity_drift",
                        "key": "BTCUSDT:LONG",
                        "localQuantity": 1.0,
                        "exchangeQuantity": 2.0,
                    },
                ),
                True,
            )
            actions = []
            runner._reconcile_quantity_drift(
                state,
                reconciliation,
                [
                    {
                        "symbol": "BTCUSDT",
                        "positionSide": "LONG",
                        "side": "SELL",
                        "clientOrderId": "lime_protect_BTCUSDT_cycle_s",
                        "orderType": "STOP_MARKET",
                        "algoStatus": "NEW",
                        "closePosition": True,
                        "reduceOnly": True,
                        "triggerPrice": "97.5",
                    },
                    {
                        "symbol": "BTCUSDT",
                        "positionSide": "LONG",
                        "side": "SELL",
                        "clientOrderId": "lime_takeprofit_BTCUSDT_cycle_t",
                        "orderType": "TAKE_PROFIT_MARKET",
                        "algoStatus": "NEW",
                        "closePosition": True,
                        "reduceOnly": True,
                        "triggerPrice": "102.5",
                    },
                ],
                actions,
            )
            item = state["positions"]["BTCUSDT:LONG"]
            self.assertEqual(item["quantity"], 2.0)
            self.assertEqual(item["entryPrice"], 99.0)
            self.assertEqual(item["stopPrice"], 97.5)
            self.assertEqual(item["takeProfitPrice"], 102.5)
            self.assertEqual(actions[0]["type"], "quantity_drift_reconciled")

    def test_closed_managed_position_with_absent_protections_clears_after_one_cycle(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "collectExtendedPublicData": False,
                    "symbols": ["BTCUSDT"],
                },
                config_path=root / "config.json",
                project_dir=root,
            )
            runner = AutonomousRunner(
                config,
                FakePublic(),
                None,
                AuditLogger(root / "logs"),
                MarketDataStore(root / "data"),
                StateStore(root / "state.json"),
            )
            state = {
                "positions": {
                    "BTCUSDT:BOTH": {
                        "managedByBot": True,
                        "symbol": "BTCUSDT",
                        "positionSide": "BOTH",
                        "entryClientOrderId": "entry-id",
                        "stopClientOrderId": "stop-id",
                        "takeProfitClientOrderId": "take-id",
                        "trailingClientOrderId": "trail-id",
                        "missingCycles": 0,
                    }
                }
            }
            actions = []
            errors = []
            runner._merge_managed_state(
                state,
                ReconciliationResult((), (), True),
                [],
                actions,
                errors,
                positions_available=True,
                open_orders_available=True,
            )
            self.assertNotIn("BTCUSDT:BOTH", state["positions"])
            self.assertTrue(any(item.get("type") == "managed_position_closed_observation" for item in actions))
            self.assertEqual(errors, [])

    def test_exchange_side_close_records_symbol_net_pnl_delta_since_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "collectExtendedPublicData": False,
                    "symbols": ["BTCUSDT"],
                },
                config_path=root / "config.json",
                project_dir=root,
            )
            runner = AutonomousRunner(
                config,
                FakePublic(),
                None,
                AuditLogger(root / "logs"),
                MarketDataStore(root / "data"),
                StateStore(root / "state.json"),
            )
            state = {
                "positions": {
                    "BTCUSDT:BOTH": {
                        "managedByBot": True,
                        "symbol": "BTCUSDT",
                        "positionSide": "BOTH",
                        "entryClientOrderId": "entry-id",
                        "stopClientOrderId": "stop-id",
                        "takeProfitClientOrderId": "take-id",
                        "entryDailyNetPnlBySymbol": {"BTCUSDT": 0.0},
                        "missingCycles": 0,
                    }
                }
            }
            account = AccountSnapshot(
                collected_at="2026-08-15T00:01:00Z",
                total_wallet_balance=100.0,
                total_margin_balance=100.0,
                available_balance=100.0,
                total_unrealized_profit=0.0,
                total_maint_margin=0.0,
                total_initial_margin=0.0,
                margin_ratio_pct=0.0,
                daily_realized_pnl=-1.0,
                daily_funding_fee=0.0,
                daily_commission=0.0,
                daily_net_pnl_by_symbol={"BTCUSDT": -1.0},
            )
            actions = []
            errors = []
            runner._merge_managed_state(
                state,
                ReconciliationResult((), (), True),
                [],
                actions,
                errors,
                positions_available=True,
                open_orders_available=True,
                account=account,
            )
            observation = next(
                item for item in actions if item.get("type") == "managed_position_closed_observation"
            )
            self.assertAlmostEqual(observation["observationPnlDelta"], -1.0)
            self.assertEqual(observation["pnlBasis"], "dailyNetPnlBySymbol_since_entry")

    def test_confirmed_market_close_observation_does_not_repeat_pnl(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "collectExtendedPublicData": False,
                    "symbols": ["BTCUSDT"],
                },
                config_path=root / "config.json",
                project_dir=root,
            )
            runner = AutonomousRunner(
                config,
                FakePublic(),
                None,
                AuditLogger(root / "logs"),
                MarketDataStore(root / "data"),
                StateStore(root / "state.json"),
            )
            runner._expected_closed_keys.add("BTCUSDT:BOTH")
            state = {
                "positions": {
                    "BTCUSDT:BOTH": {
                        "managedByBot": True,
                        "symbol": "BTCUSDT",
                        "positionSide": "BOTH",
                        "entryClientOrderId": "entry-id",
                        "stopClientOrderId": "stop-id",
                        "entryDailyNetPnlBySymbol": {"BTCUSDT": 0.0},
                        "missingCycles": 0,
                    }
                }
            }
            account = AccountSnapshot(
                collected_at="2026-08-15T00:01:00Z",
                total_wallet_balance=100.0,
                total_margin_balance=100.0,
                available_balance=100.0,
                total_unrealized_profit=0.0,
                total_maint_margin=0.0,
                total_initial_margin=0.0,
                margin_ratio_pct=0.0,
                daily_realized_pnl=-1.0,
                daily_funding_fee=0.0,
                daily_commission=0.0,
                daily_net_pnl_by_symbol={"BTCUSDT": -1.0},
            )
            actions = []
            errors = []
            runner._merge_managed_state(
                state,
                ReconciliationResult((), (), True),
                [],
                actions,
                errors,
                positions_available=True,
                open_orders_available=True,
                account=account,
            )
            observation = next(
                item for item in actions if item.get("type") == "managed_position_closed_observation"
            )
            self.assertTrue(observation["correlatedExitEvaluation"])
            self.assertNotIn("observationPnlDelta", observation)
            self.assertNotIn("pnlBasis", observation)

    def test_account_open_allowed_ignores_daily_realized_loss(self):
        class LossPrivate(FakePrivate):
            def get_income(self, **kwargs):
                return [{"symbol": "BTCUSDT", "incomeType": "REALIZED_PNL", "income": "-40"}]

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {
                    "apiKey": "key",
                    "secretKey": "secret",
                    "dryRun": True,
                    "enablePrivateReadOnly": True,
                    "collectExtendedPublicData": False,
                    "symbols": ["BTCUSDT"],
                },
                config_path=root / "config.json",
                project_dir=root,
            )
            runner = AutonomousRunner(
                config,
                FakePublic(),
                LossPrivate(),
                AuditLogger(root / "logs", sensitive_values=("key", "secret")),
                MarketDataStore(root / "data", sensitive_values=("key", "secret")),
                StateStore(root / "state.json"),
            )
            record = runner.run_once()
            self.assertTrue(record["account"]["openAllowed"])
            reasons = [reason for action in record["actions"] for reason in action.get("risk", {}).get("reasons", [])]
            self.assertNotIn("当日亏损达到上限", reasons)
            self.assertNotIn("该交易对当日亏损达到上限", reasons)

    def test_configured_timeout_closes_managed_position(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "maxPositionAgeSeconds": 60,
                    "collectExtendedPublicData": False,
                    "symbols": ["BTCUSDT"],
                },
                config_path=root / "config.json",
                project_dir=root,
            )
            runner = AutonomousRunner(
                config,
                FakePublic(),
                None,
                AuditLogger(root / "logs"),
                MarketDataStore(root / "data"),
                StateStore(root / "state.json"),
            )
            old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
            position = PositionSnapshot("BTCUSDT", 1.0, 100.0, 101.0, 1.0, None, 10, "cross", False, "BOTH", 101.0, None)
            actions = []
            errors = []
            runner._exit_actions(
                {"BTCUSDT": type("Signal", (), {"direction": "FLAT"})()},
                ReconciliationResult((position,), (), False),
                actions,
                errors,
                "cycle",
                state={"positions": {"BTCUSDT:BOTH": {"managedByBot": True, "openedAt": old}}},
            )
            self.assertEqual(actions[0]["reason"], "超时平仓")
            self.assertFalse(actions[0]["submitted"])

    def test_profitable_flat_signal_locks_before_reversal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "collectExtendedPublicData": False,
                    "symbols": ["BTCUSDT"],
                    "minSignalStrength": 0.5,
                },
                config_path=root / "config.json",
                project_dir=root,
            )
            runner = AutonomousRunner(
                config,
                FakePublic(),
                None,
                AuditLogger(root / "logs"),
                MarketDataStore(root / "data"),
                StateStore(root / "state.json"),
            )
            position = PositionSnapshot(
                "BTCUSDT", 1.0, 100.0, 101.0, 1.0, None, 10, "cross", False, "BOTH", 100.0, None
            )
            actions = []
            errors = []
            runner._exit_actions(
                {"BTCUSDT": type("Signal", (), {"direction": "FLAT", "strength": 0.0})()},
                ReconciliationResult((position,), (), False),
                actions,
                errors,
                "cycle",
                state={"positions": {"BTCUSDT:BOTH": {"managedByBot": True}}},
            )
            self.assertEqual(actions[0]["reason"], "趋势走弱且已有净浮盈，提前锁定")
            self.assertFalse(actions[0]["submitted"])
            self.assertGreater(actions[0]["profitLock"]["grossUnrealizedProfit"], actions[0]["profitLock"]["feeAwareProfitFloor"])

    def test_exit_uses_fresh_market_mark_instead_of_stale_private_profit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "collectExtendedPublicData": False,
                    "symbols": ["BTCUSDT"],
                    "minSignalStrength": 0.5,
                },
                config_path=root / "config.json",
                project_dir=root,
            )
            runner = AutonomousRunner(
                config,
                FakePublic(),
                None,
                AuditLogger(root / "logs"),
                MarketDataStore(root / "data"),
                StateStore(root / "state.json"),
            )
            # The private snapshot says +1.0, but the full-market scan finds
            # a fresh mark below entry.  A stale profit must not trigger a
            # discretionary market close.
            position = PositionSnapshot(
                "BTCUSDT", 1.0, 100.0, 100.0, 1.0, None, 10, "cross", False, "BOTH", 100.0, None
            )
            snapshot = type(
                "Snapshot",
                (),
                {
                    "premium": {"markPrice": 99.95},
                    "ticker": {"lastPrice": 99.95},
                    "indicators": {"1m": {"atrPct": 0.1}},
                },
            )()
            actions = []
            errors = []
            runner._exit_actions(
                {"BTCUSDT": type("Signal", (), {"direction": "FLAT", "strength": 0.0})()},
                ReconciliationResult((position,), (), False),
                actions,
                errors,
                "cycle",
                state={"positions": {"BTCUSDT:BOTH": {"managedByBot": True}}},
                market_snapshots={"BTCUSDT": snapshot},
            )
            self.assertEqual(actions, [])
            self.assertEqual(errors, [])

    def test_tighten_protective_stop_places_replacement_before_cancel(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "collectExtendedPublicData": False,
                    "symbols": ["BTCUSDT"],
                    "adaptiveStopsEnabled": True,
                    "atrStopMultiplier": 1.0,
                    "maxAdaptiveStopLossPct": 0.03,
                },
                config_path=root / "config.json",
                project_dir=root,
            )
            runner = AutonomousRunner(
                config,
                FakePublic(),
                None,
                AuditLogger(root / "logs"),
                MarketDataStore(root / "data"),
                StateStore(root / "state.json"),
            )
            calls = []
            runner.executor.ensure_protective_stop = lambda intent, rules=None: (
                calls.append(("place", float(intent.stop_price)))
                or {
                    "submitted": True,
                    "status": "NEW",
                    "clientAlgoId": intent.stop_client_id(),
                }
            )
            runner.executor.cancel_orders = lambda symbol, ids, **kwargs: (
                calls.append(("cancel", tuple(ids)))
                or {"errors": [], "status": "cancelled"}
            )
            position = PositionSnapshot(
                "BTCUSDT", 1.0, 100.0, 110.0, 10.0, None, 10, "cross", False, "BOTH", 110.0, None
            )
            snapshot = type(
                "Snapshot",
                (),
                {"source_errors": (), "indicators": {"15m": {"atrPct": 1.0}}},
            )()
            actions = []
            errors = []
            runner._tighten_protective_stop(
                position,
                {
                    "managedByBot": True,
                    "stopClientOrderId": "old-stop",
                    "stopPrice": 95.0,
                    "takeProfitPrice": 110.0,
                },
                actions=actions,
                errors=errors,
                cycle_id="cycle",
                market_snapshot=snapshot,
                open_orders=[],
            )
            self.assertEqual(calls[0][0], "place")
            self.assertEqual(calls[1], ("cancel", ("old-stop",)))
            self.assertEqual(actions[0]["status"], "stop_tightened")
            self.assertGreater(runner._managed_updates["BTCUSDT:BOTH"]["stopPrice"], 95.0)
            self.assertEqual(errors, [])

    def test_protection_audit_tightens_legacy_stop_with_trailing_enabled(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "collectExtendedPublicData": False,
                    "symbols": ["BTCUSDT"],
                    "adaptiveStopsEnabled": True,
                    "atrBreakoutEnabled": True,
                    "enableTrailingStopOrder": True,
                    "atrStopMultiplier": 1.0,
                    "maxAdaptiveStopLossPct": 0.03,
                },
                config_path=root / "config.json",
                project_dir=root,
            )
            runner = AutonomousRunner(
                config,
                FakePublic(),
                None,
                AuditLogger(root / "logs"),
                MarketDataStore(root / "data"),
                StateStore(root / "state.json"),
            )
            calls = []
            runner._tighten_protective_stop = lambda *args, **kwargs: calls.append(
                (args[0].symbol, kwargs.get("market_snapshot"))
            )
            position = PositionSnapshot(
                "BTCUSDT", 1.0, 100.0, 110.0, 10.0, None, 10, "cross", False, "BOTH", 110.0, None
            )
            snapshot = type(
                "Snapshot",
                (),
                {"source_errors": (), "indicators": {"15m": {"atrPct": 1.0}}},
            )()
            state = {
                "positions": {
                    "BTCUSDT:BOTH": {
                        "managedByBot": True,
                        "stopClientOrderId": "old-stop",
                        "takeProfitClientOrderId": "tp",
                        "trailingClientOrderId": "trail",
                        "stopPrice": 95.0,
                        "takeProfitPrice": 110.0,
                    }
                },
                "pendingEntries": {},
            }
            actions = []
            errors = []
            runner._protection_actions(
                state,
                ReconciliationResult((position,), (), False),
                [
                    {"clientOrderId": "old-stop"},
                    {"clientOrderId": "tp"},
                    {"clientOrderId": "trail"},
                ],
                actions,
                errors,
                "cycle",
                positions_available=True,
                open_orders_available=True,
                market_snapshots={"BTCUSDT": snapshot},
            )
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], "BTCUSDT")
            self.assertEqual(errors, [])

    def test_tighten_unknown_order_is_deferred_without_safe_mode_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "collectExtendedPublicData": False,
                    "symbols": ["BTCUSDT"],
                    "adaptiveStopsEnabled": True,
                    "atrBreakoutEnabled": True,
                },
                config_path=root / "config.json",
                project_dir=root,
            )
            runner = AutonomousRunner(
                config,
                FakePublic(),
                None,
                AuditLogger(root / "logs"),
                MarketDataStore(root / "data"),
                StateStore(root / "state.json"),
            )
            runner.executor.ensure_protective_stop = lambda intent, rules=None: (
                (_ for _ in ()).throw(BinanceAPIError("unknown", code=-2013))
            )
            position = PositionSnapshot(
                "BTCUSDT", 1.0, 100.0, 110.0, 10.0, None, 10, "cross", False, "BOTH", 110.0, None
            )
            snapshot = type(
                "Snapshot",
                (),
                {"source_errors": (), "indicators": {"15m": {"atrPct": 1.0}}},
            )()
            actions = []
            errors = []
            runner._tighten_protective_stop(
                position,
                {"stopClientOrderId": "old-stop", "stopPrice": 95.0, "takeProfitPrice": 110.0},
                actions=actions,
                errors=errors,
                cycle_id="cycle",
                market_snapshot=snapshot,
                open_orders=[],
            )
            self.assertEqual(errors, [])
            self.assertEqual(actions[0]["status"], "stop_tighten_deferred_unknown")
            self.assertEqual(actions[0]["code"], -2013)

    def test_weak_opposite_signal_is_deferred_when_loss_is_small(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "collectExtendedPublicData": False,
                    "symbols": ["BTCUSDT"],
                    "minSignalStrength": 0.5,
                },
                config_path=root / "config.json",
                project_dir=root,
            )
            runner = AutonomousRunner(
                config,
                FakePublic(),
                None,
                AuditLogger(root / "logs"),
                MarketDataStore(root / "data"),
                StateStore(root / "state.json"),
            )
            position = PositionSnapshot(
                "BTCUSDT", 1.0, 100.0, 99.96, -0.04, None, 10, "cross", False, "BOTH", 99.96, None
            )
            actions = []
            errors = []
            runner._exit_actions(
                {"BTCUSDT": type("Signal", (), {"direction": "SHORT", "strength": 0.55})()},
                ReconciliationResult((position,), (), False),
                actions,
                errors,
                "cycle",
                state={"positions": {"BTCUSDT:BOTH": {"managedByBot": True}}},
            )
            self.assertEqual(actions[0]["type"], "exit_deferred")
            self.assertIn("弱反向", actions[0]["reason"])
            self.assertEqual(errors, [])

    def test_confirmed_opposite_signal_exits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "collectExtendedPublicData": False,
                    "symbols": ["BTCUSDT"],
                    "minSignalStrength": 0.5,
                },
                config_path=root / "config.json",
                project_dir=root,
            )
            runner = AutonomousRunner(
                config,
                FakePublic(),
                None,
                AuditLogger(root / "logs"),
                MarketDataStore(root / "data"),
                StateStore(root / "state.json"),
            )
            position = PositionSnapshot(
                "BTCUSDT", 1.0, 100.0, 99.96, -0.04, None, 10, "cross", False, "BOTH", 99.96, None
            )
            actions = []
            errors = []
            runner._exit_actions(
                {"BTCUSDT": type("Signal", (), {"direction": "SHORT", "strength": 0.65})()},
                ReconciliationResult((position,), (), False),
                actions,
                errors,
                "cycle",
                state={"positions": {"BTCUSDT:BOTH": {"managedByBot": True}}},
            )
            self.assertEqual(actions[0]["type"], "exit_evaluation")
            self.assertEqual(actions[0]["reason"], "确认反转")
            self.assertFalse(actions[0]["submitted"])
            self.assertEqual(errors, [])

    def test_pending_unprotected_position_gets_stop_repair_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "collectExtendedPublicData": False,
                    "symbols": ["BTCUSDT"],
                },
                config_path=root / "config.json",
                project_dir=root,
            )
            runner = AutonomousRunner(
                config,
                FakePublic(),
                None,
                AuditLogger(root / "logs"),
                MarketDataStore(root / "data"),
                StateStore(root / "state.json"),
            )
            position = PositionSnapshot("BTCUSDT", 1.0, 100.0, 101.0, 1.0, None, 10, "cross", False, "BOTH", 101.0, None)
            state = {
                "positions": {},
                "pendingEntries": {
                    "BTCUSDT:BOTH": {
                        # The exchange position is authoritative even when
                        # the state merge did not persist this marker yet.
                        "cycleId": "cycle",
                        "stopPrice": 99.0,
                        "takeProfitPrice": 102.0,
                    }
                },
            }
            actions = []
            errors = []
            runner._protection_actions(
                state,
                ReconciliationResult((position,), (), True),
                [],
                actions,
                errors,
                "repair-cycle",
                positions_available=True,
                open_orders_available=True,
            )
            self.assertEqual(errors, [])
            self.assertEqual(actions[0]["status"], "pending_entry_stop_repaired")
            self.assertIn("BTCUSDT:BOTH", runner._pending_updates)

    def test_pending_position_is_adopted_after_protections_are_confirmed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "collectExtendedPublicData": False,
                    "symbols": ["BTCUSDT"],
                },
                config_path=root / "config.json",
                project_dir=root,
            )
            runner = AutonomousRunner(
                config,
                FakePublic(),
                None,
                AuditLogger(root / "logs"),
                MarketDataStore(root / "data"),
                StateStore(root / "state.json"),
            )
            position = PositionSnapshot(
                "BTCUSDT",
                1.0,
                100.0,
                101.0,
                1.0,
                None,
                10,
                "cross",
                False,
                "BOTH",
                101.0,
                None,
            )
            state = {
                "positions": {},
                "pendingEntries": {
                    "BTCUSDT:BOTH": {
                        "managedByBot": False,
                        "symbol": "BTCUSDT",
                        "positionSide": "BOTH",
                        "direction": "LONG",
                        "stopPrice": 99.0,
                        "takeProfitPrice": 102.0,
                        "stopClientOrderId": "stop-id",
                        "takeProfitClientOrderId": "take-profit-id",
                        "positionDetected": True,
                        "createdAt": "2026-01-01T00:00:00Z",
                    }
                },
            }
            reconciliation = ReconciliationResult((position,), (), True)
            open_orders = [
                {"clientOrderId": "stop-id"},
                {"clientOrderId": "take-profit-id"},
            ]
            actions = []
            errors = []
            runner._protection_actions(
                state,
                reconciliation,
                open_orders,
                actions,
                errors,
                "cycle",
                positions_available=True,
                open_orders_available=True,
            )
            runner._merge_managed_state(
                state,
                reconciliation,
                open_orders,
                actions,
                errors,
                positions_available=True,
                open_orders_available=True,
            )
            self.assertEqual(errors, [])
            self.assertTrue(state["positions"]["BTCUSDT:BOTH"]["managedByBot"])
            self.assertNotIn("BTCUSDT:BOTH", state["pendingEntries"])
            self.assertTrue(any(item.get("type") == "pending_entry_adopted" for item in actions))

    def test_bot_owned_orphan_position_repairs_take_profit_then_adopts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "collectExtendedPublicData": False,
                    "symbols": ["BTCUSDT"],
                    "riskRewardRatio": 2.0,
                },
                config_path=root / "config.json",
                project_dir=root,
            )
            runner = AutonomousRunner(
                config,
                FakePublic(),
                None,
                AuditLogger(root / "logs"),
                MarketDataStore(root / "data"),
                StateStore(root / "state.json"),
            )
            position = PositionSnapshot(
                "BTCUSDT", 1.0, 100.0, 101.0, 1.0, None, 10, "cross", False, "BOTH", 101.0, None
            )
            stop_id = "lime_protect_BTCUSDT_abc1234567_s"
            stop = {
                "_algoOrder": True,
                "symbol": "BTCUSDT",
                "positionSide": "BOTH",
                "side": "SELL",
                "orderType": "STOP_MARKET",
                "algoStatus": "NEW",
                "clientOrderId": stop_id,
                "triggerPrice": "99",
                "closePosition": True,
                "reduceOnly": True,
            }
            state = {"positions": {}, "pendingEntries": {}}
            actions = []
            errors = []
            runner._protection_actions(
                state,
                ReconciliationResult((position,), (), True),
                [stop],
                actions,
                errors,
                "cycle",
                positions_available=True,
                open_orders_available=True,
            )
            self.assertEqual(errors, [])
            self.assertTrue(any(item.get("status") == "orphan_position_take_profit_repaired" for item in actions))
            pending = runner._pending_updates["BTCUSDT:BOTH"]
            self.assertTrue(pending["autoRecovered"])
            self.assertEqual(pending["stopClientOrderId"], stop_id)
            self.assertEqual(pending["takeProfitPrice"], 102.0)

            state = {"positions": {}, "pendingEntries": {"BTCUSDT:BOTH": pending}}
            runner._pending_updates.clear()
            actions = []
            take_profit = dict(stop)
            take_profit.update(
                {
                    "orderType": "TAKE_PROFIT_MARKET",
                    "clientOrderId": pending["takeProfitClientOrderId"],
                    "triggerPrice": "102",
                }
            )
            runner._protection_actions(
                state,
                ReconciliationResult((position,), (), True),
                [stop, take_profit],
                actions,
                errors,
                "cycle-2",
                positions_available=True,
                open_orders_available=True,
            )
            runner._merge_managed_state(
                state,
                ReconciliationResult((position,), (), True),
                [stop, take_profit],
                actions,
                errors,
                positions_available=True,
                open_orders_available=True,
            )
            self.assertEqual(errors, [])
            self.assertTrue(state["positions"]["BTCUSDT:BOTH"]["managedByBot"])
            self.assertTrue(any(item.get("type") == "pending_entry_adopted" for item in actions))

    def test_confirmed_close_clears_local_intent_on_next_exchange_absence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = config_from_mapping(
                {
                    "dryRun": True,
                    "collectExtendedPublicData": False,
                    "symbols": ["BTCUSDT"],
                },
                config_path=root / "config.json",
                project_dir=root,
            )
            runner = AutonomousRunner(
                config,
                FakePublic(),
                None,
                AuditLogger(root / "logs"),
                MarketDataStore(root / "data"),
                StateStore(root / "state.json"),
            )
            runner.executor.close_position = lambda *args, **kwargs: {
                "status": "FILLED",
                "submitted": True,
            }
            position = PositionSnapshot(
                "BTCUSDT",
                1.0,
                100.0,
                101.0,
                1.0,
                None,
                10,
                "cross",
                False,
                "BOTH",
                101.0,
                None,
            )
            state = {
                "positions": {
                    "BTCUSDT:BOTH": {
                        "managedByBot": True,
                        "symbol": "BTCUSDT",
                        "positionSide": "BOTH",
                        "direction": "LONG",
                        "entryClientOrderId": "entry",
                    }
                }
            }
            actions = []
            errors = []
            runner._exit_actions(
                {"BTCUSDT": type("Signal", (), {"direction": "SHORT"})()},
                ReconciliationResult((position,), (), False),
                actions,
                errors,
                "close-cycle",
                state=state,
            )
            self.assertIn("BTCUSDT:BOTH", runner._expected_closed_keys)
            # The position snapshot used for this cycle was taken before the
            # MARKET close.  The current-cycle marker must survive that stale
            # snapshot and only be consumed by the next authoritative absence.
            runner._merge_managed_state(
                state,
                ReconciliationResult((position,), (), False),
                [],
                actions,
                errors,
                positions_available=True,
                open_orders_available=True,
                preserve_expected_keys=runner._expected_closed_this_cycle,
            )
            self.assertIn("BTCUSDT:BOTH", state["positions"])
            self.assertIn("BTCUSDT:BOTH", runner._expected_closed_keys)
            runner._merge_managed_state(
                state,
                ReconciliationResult((), (), False),
                [],
                actions,
                errors,
                positions_available=True,
                open_orders_available=True,
            )
            self.assertNotIn("BTCUSDT:BOTH", state["positions"])
            self.assertTrue(
                any(
                    item.get("type") == "managed_position_closed_observation"
                    and "已确认平仓" in item.get("reason", "")
                    for item in actions
                )
            )
            self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
