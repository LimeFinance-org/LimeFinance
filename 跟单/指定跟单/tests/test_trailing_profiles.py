from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
import queue
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import app


class DummyVar:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class FakeTrader:
    def query_algo_order(self, **_kwargs):
        return {"algoStatus": "NEW"}

    def fetch_position_snapshot(self, _symbol, _direction):
        return {"quantity": Decimal("1"), "entry_price": Decimal("100")}


class TrailingProfileTests(unittest.TestCase):
    def test_defaults_are_selected_by_symbol(self):
        self.assertEqual(
            app.trailing_settings_for_symbol("BTCUSDT", {}),
            (Decimal("1.5"), Decimal("0.5")),
        )
        self.assertEqual(
            app.trailing_settings_for_symbol("ethusdt", {}),
            (Decimal("1.5"), Decimal("0.5")),
        )
        self.assertEqual(
            app.trailing_settings_for_symbol("SOLUSDT", {}),
            (Decimal("5"), Decimal("2")),
        )

    def test_runtime_snapshot_contains_both_profiles(self):
        window = app.LatestOperationsApp.__new__(app.LatestOperationsApp)
        window.follow_mode_var = DummyVar("auto")
        window.auto_callback_threshold_var = DummyVar("0.5")
        window.open_amount_mode_var = DummyVar("ratio")
        window.fixed_open_notional_var = DummyVar("100")
        window.ratio_multiplier_var = DummyVar("1")
        window.trailing_tp_enabled_var = DummyVar(True)
        window.trailing_activation_pct_var = DummyVar("5")
        window.trailing_callback_rate_var = DummyVar("2")
        window.btc_eth_trailing_activation_pct_var = DummyVar("1.5")
        window.btc_eth_trailing_callback_rate_var = DummyVar("0.5")
        window.margin_threshold_var = DummyVar("18")

        settings = window._runtime_settings_from_gui()

        self.assertEqual(settings["trailing_activation_pct"], Decimal("5"))
        self.assertEqual(settings["trailing_callback_rate"], Decimal("2"))
        self.assertEqual(
            settings["btc_eth_trailing_activation_pct"], Decimal("1.5")
        )
        self.assertEqual(
            settings["btc_eth_trailing_callback_rate"], Decimal("0.5")
        )

    def test_old_config_gets_btc_eth_defaults(self):
        window = app.LatestOperationsApp.__new__(app.LatestOperationsApp)
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "trailing_activation_pct": "6",
                        "trailing_callback_rate": "2.5",
                    }
                ),
                encoding="utf-8",
            )
            with patch.object(app, "CONFIG_FILE", config_path):
                loaded = window._load_config()

        self.assertEqual(loaded["trailing_activation_pct"], "6")
        self.assertEqual(loaded["trailing_callback_rate"], "2.5")
        self.assertEqual(loaded["btc_eth_trailing_activation_pct"], "1.5")
        self.assertEqual(loaded["btc_eth_trailing_callback_rate"], "0.5")

    def test_matching_btc_order_is_kept_during_profile_refresh(self):
        window = app.LatestOperationsApp.__new__(app.LatestOperationsApp)
        window._runtime_settings_lock = threading.RLock()
        window._stop_event = threading.Event()
        position = app.SessionPosition(
            follower_qty=Decimal("1"),
            managed_entry_price=Decimal("100"),
            trailing_client_algo_id="lf-tp-existing",
            trailing_quantity=Decimal("1"),
            trailing_activation_pct=Decimal("1.5"),
            trailing_callback_rate=Decimal("0.5"),
        )
        context = {
            "trader": FakeTrader(),
            "trailing_tp_enabled": True,
            "trailing_activation_pct": Decimal("5"),
            "trailing_callback_rate": Decimal("2"),
            "btc_eth_trailing_activation_pct": Decimal("1.5"),
            "btc_eth_trailing_callback_rate": Decimal("0.5"),
        }

        result = window._sync_trailing_position(
            "source|BTCUSDT|LONG",
            position,
            context,
            replace_existing=False,
        )

        self.assertIn("继续有效", result)
        self.assertEqual(position.trailing_client_algo_id, "lf-tp-existing")

    def test_recent_missing_trailing_order_is_deferred_without_rebuild(self):
        window = app.LatestOperationsApp.__new__(app.LatestOperationsApp)
        window._runtime_settings_lock = threading.RLock()
        window._stop_event = threading.Event()

        class MissingTrader:
            def query_algo_order(self, **_kwargs):
                raise RuntimeError("HTTP 400: Order does not exist.")

            def fetch_position_snapshot(self, _symbol, _direction):
                return {"quantity": Decimal("1"), "entry_price": Decimal("100")}

        position = app.SessionPosition(
            follower_qty=Decimal("1"),
            managed_entry_price=Decimal("100"),
            trailing_client_algo_id="lf-tp-recent",
            trailing_quantity=Decimal("1"),
            trailing_created_at_ms=int(time.time() * 1000),
        )
        context = {
            "trader": MissingTrader(),
            "session_positions": {"source|ETHUSDT|LONG": position},
            "trailing_tp_enabled": True,
        }

        with patch.object(app, "TRAILING_ORDER_CONFIRM_RETRY_DELAYS", ()):
            events = window._reconcile_trailing_orders(context)

        self.assertEqual(events, [])
        self.assertEqual(position.trailing_client_algo_id, "lf-tp-recent")
        self.assertEqual(position.trailing_quantity, Decimal("1"))

    def test_recent_missing_trailing_order_blocks_rebuild_during_sync(self):
        window = app.LatestOperationsApp.__new__(app.LatestOperationsApp)
        window._runtime_settings_lock = threading.RLock()
        window._stop_event = threading.Event()

        class MissingTrader:
            def __init__(self):
                self.place_calls = 0

            def query_algo_order(self, **_kwargs):
                raise RuntimeError("HTTP 400: Order does not exist.")

            def fetch_position_snapshot(self, _symbol, _direction):
                return {"quantity": Decimal("1"), "entry_price": Decimal("100")}

            def place_trailing_stop_order(self, **_kwargs):
                self.place_calls += 1
                return {"algoStatus": "NEW", "clientAlgoId": "lf-tp-new"}

        trader = MissingTrader()
        position = app.SessionPosition(
            follower_qty=Decimal("1"),
            managed_entry_price=Decimal("100"),
            trailing_client_algo_id="lf-tp-recent",
            trailing_quantity=Decimal("1"),
            trailing_created_at_ms=int(time.time() * 1000),
        )
        context = {
            "trader": trader,
            "session_positions": {"source|ETHUSDT|LONG": position},
            "trailing_tp_enabled": True,
            "trailing_activation_pct": Decimal("5"),
            "trailing_callback_rate": Decimal("2"),
            "btc_eth_trailing_activation_pct": Decimal("1.5"),
            "btc_eth_trailing_callback_rate": Decimal("0.5"),
        }

        with patch.object(app, "TRAILING_ORDER_CONFIRM_RETRY_DELAYS", ()):
            result = window._sync_trailing_position(
                "source|ETHUSDT|LONG",
                position,
                context,
                replace_existing=False,
            )

        self.assertIn("暂未同步", result)
        self.assertEqual(position.trailing_client_algo_id, "lf-tp-recent")
        self.assertEqual(trader.place_calls, 0)


def make_operation(
    fingerprint: str,
    *,
    source_id: str = "12345678",
    side: str = "BUY",
    position_side: str = "LONG",
    quantity: str = "1",
    price: str = "100",
) -> app.Operation:
    return app.Operation(
        symbol="ETHUSDT",
        side=side,
        position_side=position_side,
        order_type="MARKET",
        executed_qty=Decimal(quantity),
        avg_price=Decimal(price),
        total_pnl=Decimal("0"),
        order_time=1_700_000_000_000,
        order_update_time=1_700_000_000_000,
        fingerprint=fingerprint,
        raw={"quoteAsset": "USDT"},
        source_id=source_id,
        source_label="测试来源 (12345678)",
    )


class FakeMarkPriceClient:
    def __init__(self, *, fail: bool = False):
        self.fail = fail

    def fetch_mark_price(self, _symbol):
        if self.fail:
            raise RuntimeError("mark price unavailable")
        return Decimal("100")


class FakeTrader:
    def __init__(self, *, order_result=None, place_error=None, query_error=None):
        self.order_result = order_result
        self.place_error = place_error
        self.query_error = query_error
        self.place_calls = 0

    def query_algo_order(self, **_kwargs):
        return {"algoStatus": "NEW"}

    def symbol_filters(self, _symbol):
        return {
            "market_step_size": Decimal("1"),
            "market_min_qty": Decimal("1"),
            "market_max_qty": Decimal("100000"),
            "min_notional": Decimal("1"),
            "price_tick_size": Decimal("0.01"),
        }

    def fetch_position_snapshot(self, _symbol, _direction):
        return {"quantity": Decimal("1"), "entry_price": Decimal("100")}

    def fetch_position_leverage(self, _symbol, _direction):
        return Decimal("1")

    def place_market_order(self, *_args):
        self.place_calls += 1
        if self.place_error is not None:
            raise self.place_error
        return self.order_result or {
            "status": "FILLED",
            "executedQty": "1",
            "avgPrice": "100",
        }

    def query_order_by_client_id(self, *_args):
        if self.query_error is not None:
            raise self.query_error
        return self.order_result


class DynamicFollowTrader(FakeTrader):
    def __init__(self, snapshots, **kwargs):
        super().__init__(**kwargs)
        self.snapshots = list(snapshots)
        self.margin_snapshot_calls = 0
        self.order_args = None

    def fetch_margin_snapshot(self):
        self.margin_snapshot_calls += 1
        if not self.snapshots:
            raise RuntimeError("no margin snapshot")
        return self.snapshots.pop(0)

    def place_market_order(self, *args):
        self.order_args = args
        return super().place_market_order(*args)


def make_follow_context(trader, *, source_cap: str | None = None):
    source_configs = {}
    if source_cap is not None:
        source_configs["12345678"] = {"max_margin_pct": source_cap}
    return {
        "trader": trader,
        "planner": app.FollowOrderPlanner(),
        "order_states": {},
        "session_positions": {},
        "source_owners": {},
        "pending_entries": {},
        "source_configs": source_configs,
        "leverage_cache": {},
        "source_count": 1,
        "ratio": None,
        "base_ratios": {},
        "ratios": {},
        "ratio_multiplier": Decimal("1"),
        "open_amount_mode": "fixed",
        "fixed_open_notional": Decimal("100"),
        "margin_guard_ready": True,
        "margin_ratio_pct": Decimal("0"),
        "margin_threshold_pct": Decimal("18"),
        "margin_latest_total_margin_balance": Decimal("100"),
        "trailing_tp_enabled": False,
        "fixed_entry_minutes": {},
    }


class FollowStateAndExecutionTests(unittest.TestCase):
    def setUp(self):
        self.window = app.LatestOperationsApp.__new__(app.LatestOperationsApp)
        self.window._runtime_settings_lock = threading.RLock()
        self.window._stop_event = threading.Event()

    def test_waiting_callback_signal_is_saved_and_restored(self):
        operation = make_operation("12345678:pending")
        source = app.LeadSource(
            "12345678", "https://www.binance.com/lead-details/12345678", "测试来源"
        )
        context = make_follow_context(FakeTrader())
        context["follow_state_initialized"] = True
        context["source_labels"] = {source.portfolio_id: source.label}
        context["source_owners"] = {"ETHUSDT|LONG": source.portfolio_id}
        context["session_positions"] = {
            "12345678|ETHUSDT|LONG": app.SessionPosition(
                leader_qty=Decimal("1"), follower_qty=Decimal("0")
            )
        }
        context["pending_entries"][operation.fingerprint] = app.PendingEntry(
            operation=operation,
            action_label="开仓",
            target_price=Decimal("100"),
        )
        context["order_states"][operation.fingerprint] = {
            "status": "waiting_callback",
            "entry_mode": "callback",
            "entry_revision": "7",
            "fixed_minute_reserved": "0",
        }
        self.window._follow_state_lock = threading.RLock()

        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "follow_state.json"
            with patch.object(app, "FOLLOW_STATE_FILE", state_path):
                self.window._save_follow_state(context)
                saved = self.window._load_follow_state()
                self.assertEqual(len(saved["pending_entries"]), 1)
                self.assertEqual(
                    saved["pending_entries"][0]["target_price"], "100"
                )

                self.window._persisted_follow_state = saved
                self.window._events = queue.Queue()
                self.window._signal_history_lock = threading.RLock()
                self.window._signal_history = {}
                self.window._signal_history_labels = {}
                self.window._follow_results = {}
                restored_context = {
                    "trader": object(),
                    "session_positions": {},
                    "source_owners": {},
                    "pending_entries": {},
                    "order_states": {},
                    "follow_state_initialized": False,
                }
                self.window._restore_follow_state(
                    [source], restored_context, []
                )

        restored = restored_context["pending_entries"].get(operation.fingerprint)
        self.assertIsNotNone(restored)
        self.assertEqual(restored.target_price, Decimal("100"))
        self.assertEqual(
            restored_context["order_states"][operation.fingerprint]["status"],
            "waiting_callback",
        )

    def test_ratio_first_open_basis_is_persisted(self):
        context = make_follow_context(FakeTrader())
        context["follow_state_initialized"] = True
        context["source_labels"] = {"12345678": "测试来源"}
        context["session_positions"] = {
            "12345678|ETHUSDT|LONG": app.SessionPosition(
                leader_qty=Decimal("2"),
                follower_qty=Decimal("1"),
                ratio_baseline_leader_notional=Decimal("200"),
                ratio_baseline_follower_notional=Decimal("100"),
            )
        }
        context["source_owners"] = {"ETHUSDT|LONG": "12345678"}
        self.window._follow_state_lock = threading.RLock()

        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "follow_state.json"
            with patch.object(app, "FOLLOW_STATE_FILE", state_path):
                self.window._save_follow_state(context)
                loaded = self.window._load_follow_state()

        self.assertEqual(
            loaded["positions"][0]["ratio_baseline_leader_notional"], "200"
        )
        self.assertEqual(
            loaded["positions"][0]["ratio_baseline_follower_notional"], "100"
        )

    def test_flat_position_clears_ratio_first_open_basis(self):
        context = make_follow_context(FakeTrader())
        context["session_positions"] = {
            "12345678|ETHUSDT|LONG": app.SessionPosition(
                leader_qty=Decimal("1"),
                follower_qty=Decimal("0"),
                baseline_leader_notional=Decimal("100"),
                ratio_baseline_leader_notional=Decimal("200"),
                ratio_baseline_follower_notional=Decimal("100"),
            )
        }
        operation = make_operation(
            "12345678:flat", side="SELL", position_side="LONG"
        )

        self.window._advance_session_leader_position(operation, "全部平仓", context)

        position = context["session_positions"]["12345678|ETHUSDT|LONG"]
        self.assertEqual(position.baseline_leader_notional, Decimal("0"))
        self.assertEqual(position.ratio_baseline_leader_notional, Decimal("0"))
        self.assertEqual(position.ratio_baseline_follower_notional, Decimal("0"))

    def test_source_margin_block_advances_leader_once(self):
        window = self.window
        trader = FakeTrader()
        window._client = FakeMarkPriceClient()
        context = make_follow_context(trader, source_cap="1")
        operation = make_operation("12345678:cap")

        text = window._execute_follow(
            operation, "开仓", context, advance_leader_position=True
        )

        self.assertIn("超过上限", text)
        position = context["session_positions"]["12345678|ETHUSDT|LONG"]
        self.assertEqual(position.leader_qty, Decimal("1"))
        self.assertEqual(trader.place_calls, 0)

    def test_ratio_execution_refreshes_margin_before_order(self):
        window = self.window
        window._client = FakeMarkPriceClient()
        trader = DynamicFollowTrader(
            [
                {
                    "total_margin_balance": Decimal("500"),
                    "total_maint_margin": Decimal("1"),
                }
            ]
        )
        context = make_follow_context(trader)
        context.update(
            {
                "open_amount_mode": "ratio",
                "leader_margins": {"12345678": Decimal("1000")},
                "source_count": 1,
                "ratio": Decimal("0.1"),
                "base_ratios": {"12345678": Decimal("0.1")},
                "ratios": {"12345678": Decimal("0.1")},
                "margin_latest_total_margin_balance": Decimal("100"),
                "margin_guard_ready": True,
                "margin_open_blocked": False,
            }
        )
        window._save_follow_state = lambda _context: None
        operation = make_operation("12345678:dynamic", quantity="2", price="100")

        text = window._execute_follow(
            operation, "开仓", context, advance_leader_position=True
        )

        self.assertIn("已成交", text)
        self.assertEqual(trader.margin_snapshot_calls, 1)
        self.assertIsNotNone(trader.order_args)
        # 最新余额 500 / 带单保证金 1000 = 0.5，带单名义 200，
        # 因此按标记价 100 提交 1 个合约币。
        self.assertEqual(trader.order_args[3], Decimal("1"))
        self.assertEqual(context["base_ratios"]["12345678"], Decimal("0.5"))
        position = context["session_positions"]["12345678|ETHUSDT|LONG"]
        self.assertEqual(position.ratio_baseline_leader_notional, Decimal("200"))
        self.assertEqual(position.ratio_baseline_follower_notional, Decimal("100"))

    def test_failed_close_keeps_leader_and_follower_state(self):
        window = self.window
        window._client = FakeMarkPriceClient(fail=True)
        context = make_follow_context(FakeTrader())
        operation = make_operation(
            "12345678:close-fail", side="SELL", position_side="LONG"
        )
        context["session_positions"]["12345678|ETHUSDT|LONG"] = app.SessionPosition(
            leader_qty=Decimal("1"), follower_qty=Decimal("1")
        )
        context["source_owners"]["ETHUSDT|LONG"] = "12345678"

        text = window._execute_follow(
            operation, "全部平仓", context, advance_leader_position=True
        )

        self.assertIn("下单前检查失败", text)
        position = context["session_positions"]["12345678|ETHUSDT|LONG"]
        self.assertEqual(position.leader_qty, Decimal("1"))
        self.assertEqual(position.follower_qty, Decimal("1"))
        self.assertEqual(context["source_owners"]["ETHUSDT|LONG"], "12345678")

    def test_unknown_close_keeps_leader_and_follower_state(self):
        window = self.window
        window._client = FakeMarkPriceClient()
        trader = FakeTrader(
            place_error=RuntimeError("submit timeout"),
            query_error=RuntimeError("order lookup unavailable"),
        )
        context = make_follow_context(trader)
        operation = make_operation(
            "12345678:close-unknown", side="SELL", position_side="LONG"
        )
        context["session_positions"]["12345678|ETHUSDT|LONG"] = app.SessionPosition(
            leader_qty=Decimal("1"), follower_qty=Decimal("1")
        )
        context["source_owners"]["ETHUSDT|LONG"] = "12345678"

        text = window._execute_follow(
            operation, "全部平仓", context, advance_leader_position=True
        )

        self.assertIn("结果未知", text)
        position = context["session_positions"]["12345678|ETHUSDT|LONG"]
        self.assertEqual(position.leader_qty, Decimal("1"))
        self.assertEqual(position.follower_qty, Decimal("1"))
        self.assertEqual(context["source_owners"]["ETHUSDT|LONG"], "12345678")

    def test_partial_close_does_not_clear_leader_state(self):
        window = self.window
        window._client = FakeMarkPriceClient()
        trader = FakeTrader(
            order_result={
                "status": "PARTIALLY_FILLED",
                "executedQty": "0.4",
                "avgPrice": "100",
            }
        )
        context = make_follow_context(trader)
        operation = make_operation(
            "12345678:close-partial", side="SELL", position_side="LONG"
        )
        context["session_positions"]["12345678|ETHUSDT|LONG"] = app.SessionPosition(
            leader_qty=Decimal("1"), follower_qty=Decimal("1")
        )
        context["source_owners"]["ETHUSDT|LONG"] = "12345678"
        window._save_follow_state = lambda _ctx: None

        text = window._execute_follow(
            operation, "全部平仓", context, advance_leader_position=True
        )

        self.assertIn("部分成交", text)
        position = context["session_positions"]["12345678|ETHUSDT|LONG"]
        self.assertEqual(position.leader_qty, Decimal("1"))
        self.assertEqual(position.follower_qty, Decimal("0.6"))
        self.assertEqual(context["order_states"][operation.fingerprint]["partial"], "1")


if __name__ == "__main__":
    unittest.main()
