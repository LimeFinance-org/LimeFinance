from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import app


def make_operation(fingerprint: str = "source:signal") -> app.Operation:
    return app.Operation(
        symbol="ETHUSDT",
        side="BUY",
        position_side="LONG",
        order_type="MARKET",
        executed_qty=Decimal("1"),
        avg_price=Decimal("100"),
        total_pnl=Decimal("0"),
        order_time=1_700_000_000_000,
        order_update_time=1_700_000_000_000,
        fingerprint=fingerprint,
        raw={"quoteAsset": "USDT"},
        source_id="source",
        source_label="测试来源 (source)",
    )


class MarginClient:
    def fetch_leader_margin(self, _source_id):
        return Decimal("1000")


class DynamicMarginTrader:
    def __init__(self, snapshots):
        self.snapshots = list(snapshots)
        self.calls = 0

    def fetch_margin_snapshot(self):
        self.calls += 1
        if not self.snapshots:
            raise RuntimeError("no more snapshots")
        return self.snapshots.pop(0)


class PnlTrader:
    def __init__(self, values):
        self.values = dict(values)
        self.calls = []

    def fetch_order_realized_pnl(self, symbol, order_id):
        self.calls.append((symbol, str(order_id)))
        return self.values[str(order_id)]


class SignalMetricTests(unittest.TestCase):
    def setUp(self):
        self.window = app.LatestOperationsApp.__new__(app.LatestOperationsApp)
        self.window._runtime_settings_lock = threading.RLock()
        self.window._signal_history_lock = threading.RLock()
        self.window._signal_history = {}
        self.window._signal_history_labels = {}
        self.window._follow_results = {}
        self.window._stop_event = threading.Event()
        self.window._leader_margin_cache = {}
        self.window._client = MarginClient()
        self.window._save_signal_history = lambda: None

    def test_leader_ratio_is_notional_divided_by_margin(self):
        operation = make_operation()

        enriched = self.window._operation_with_signal_metrics(
            operation, {"leader_margins": {}, "pending_pnl_orders": {}}
        )

        self.assertEqual(enriched.leader_ratio_pct, Decimal("10"))
        self.assertEqual(enriched.leader_ratio_text(), "10%")

    def test_ratio_planner_keeps_signal_notional_units(self):
        """POL 类低价币不能因为价格小于 1 而意外少下一个数量级。"""
        operation = app.replace(
            make_operation(),
            symbol="POLUSDT",
            executed_qty=Decimal("47260"),
            avg_price=Decimal("0.10145"),
        )
        order, note = app.FollowOrderPlanner().plan(
            operation,
            "开仓",
            Decimal("0.930867711809"),
            Decimal("0.10141225"),
            Decimal("0"),
            Decimal("0"),
            Decimal("0"),
            Decimal("1"),
            Decimal("1"),
            Decimal("3000000"),
            Decimal("5"),
            "lf-test-ratio-units",
        )

        self.assertIsNotNone(order)
        self.assertEqual(order.quantity, Decimal("44009"))
        self.assertEqual(note, "")
        self.assertAlmostEqual(
            float(order.quantity * Decimal("0.10141225")),
            float(Decimal("4463.05171025")),
            places=8,
        )

    def test_ratio_margin_is_refreshed_for_each_open_attempt(self):
        trader = DynamicMarginTrader(
            [
                {
                    "total_margin_balance": Decimal("200"),
                    "total_maint_margin": Decimal("1"),
                },
                {
                    "total_margin_balance": Decimal("300"),
                    "total_maint_margin": Decimal("1"),
                },
            ]
        )
        context = {
            "trader": trader,
            "leader_margins": {"source": Decimal("1000")},
            "source_count": 1,
            "ratio": None,
            "base_ratios": {},
            "ratios": {},
            "ratio_multiplier": Decimal("1"),
            "margin_threshold_pct": Decimal("18"),
            "margin_guard_ready": True,
            "margin_open_blocked": False,
        }
        operation = make_operation()

        self.assertIsNone(self.window._refresh_ratio_before_open(operation, context))
        self.assertEqual(trader.calls, 1)
        self.assertEqual(context["margin_latest_total_margin_balance"], Decimal("200"))
        self.assertEqual(context["base_ratios"]["source"], Decimal("0.2"))
        self.assertEqual(context["ratios"]["source"], Decimal("0.2"))

        self.assertIsNone(self.window._refresh_ratio_before_open(operation, context))
        self.assertEqual(trader.calls, 2)
        self.assertEqual(context["margin_latest_total_margin_balance"], Decimal("300"))
        self.assertEqual(context["base_ratios"]["source"], Decimal("0.3"))
        self.assertEqual(context["ratios"]["source"], Decimal("0.3"))

    def test_ratio_add_uses_first_opening_basis_then_current_ratio(self):
        operation = app.replace(
            make_operation(),
            executed_qty=Decimal("5"),
            avg_price=Decimal("100"),
        )
        order, note = app.FollowOrderPlanner().plan(
            operation,
            "补仓",
            Decimal("0.5"),
            Decimal("100"),
            Decimal("0"),
            Decimal("0"),
            Decimal("0"),
            Decimal("1"),
            Decimal("1"),
            Decimal("100000"),
            Decimal("1"),
            "lf-test-ratio-baseline",
            ratio_baseline_leader_notional=Decimal("1000"),
            ratio_baseline_follower_notional=Decimal("400"),
        )

        self.assertIsNotNone(order)
        # 带单本次 500 / 首单 1000 = 0.5；首单跟单 400，
        # 再按当前比例 0.5 / 首单实际比例 0.4 调整，目标名义为 250。
        self.assertEqual(order.quantity, Decimal("2"))
        self.assertIn("首单基准", note)

    def test_history_round_trip_preserves_metric_fields(self):
        operation = app.replace(
            make_operation(),
            leader_ratio_pct=Decimal("10"),
            follower_realized_pnl=Decimal("12.5"),
            follower_pnl_event_count=2,
            follower_trailing_count=2,
            follower_pnl_pending_count=1,
            follower_pnl_order_keys=(
                "ETHUSDT:order:11",
                "ETHUSDT:order:12",
            ),
        )

        restored = app.operation_from_history_record(
            app.operation_history_record(operation, "已成交", "开仓")
        )

        self.assertIsNotNone(restored)
        self.assertEqual(restored.leader_ratio_pct, Decimal("10"))
        self.assertEqual(restored.follower_realized_pnl, Decimal("12.5"))
        self.assertEqual(restored.follower_pnl_event_count, 2)
        self.assertEqual(restored.follower_trailing_count, 2)
        self.assertEqual(restored.follower_pnl_pending_count, 1)
        self.assertEqual(len(restored.follower_pnl_order_keys), 2)

    def test_multiple_trailing_orders_are_exactly_accumulated_once(self):
        operation = make_operation()
        self.window._signal_history[operation.fingerprint] = operation
        trader = PnlTrader({"101": Decimal("12.5"), "102": Decimal("-2.5")})
        context = {
            "trader": trader,
            "pending_pnl_orders": {},
        }

        for order_id in ("101", "102"):
            added = self.window._register_follow_pnl_order(
                context,
                symbol="ETHUSDT",
                source_id="source",
                direction="LONG",
                target_fingerprint=operation.fingerprint,
                position_key="source|ETHUSDT|LONG",
                order_id=order_id,
                kind="trailing",
            )
            self.assertTrue(added)

        self.assertEqual(
            self.window._signal_history[operation.fingerprint].follower_pnl_pending_count,
            2,
        )
        resolved = self.window._reconcile_follow_pnl_orders(context)
        self.assertEqual(len(resolved), 2)
        current = self.window._signal_history[operation.fingerprint]
        self.assertEqual(current.follower_realized_pnl, Decimal("10.0"))
        self.assertEqual(current.follower_pnl_event_count, 2)
        self.assertEqual(current.follower_trailing_count, 2)
        self.assertEqual(current.follower_pnl_pending_count, 0)
        self.assertEqual(current.follower_pnl_text(), "+10 USDT · 移止×2")

        # 队列已经清空；重复对账不能把同一两张订单再次累计。
        self.assertEqual(self.window._reconcile_follow_pnl_orders(context), [])
        self.assertEqual(
            self.window._signal_history[operation.fingerprint].follower_realized_pnl,
            Decimal("10.0"),
        )

    def test_trader_sums_every_fill_for_one_order(self):
        trader = app.BinanceFuturesTrader.__new__(app.BinanceFuturesTrader)
        trader._signed_request = lambda *_args, **_kwargs: [
            {"orderId": 77, "realizedPnl": "1.25"},
            {"orderId": 77, "realizedPnl": "-0.25"},
            {"orderId": 78, "realizedPnl": "999"},
        ]

        pnl = trader.fetch_order_realized_pnl("ETHUSDT", 77)

        self.assertEqual(pnl, Decimal("1.00"))

    def test_pending_pnl_order_is_saved_for_restart(self):
        self.window._follow_state_lock = threading.RLock()
        context = {
            "follow_state_initialized": True,
            "session_positions": {},
            "source_owners": {},
            "pending_entries": {},
            "order_states": {},
            "pending_pnl_orders": {
                "ETHUSDT:order:99": {
                    "symbol": "ETHUSDT",
                    "source_id": "source",
                    "direction": "LONG",
                    "target_fingerprint": "source:signal",
                    "position_key": "source|ETHUSDT|LONG",
                    "order_id": "99",
                    "order_status": "FILLED",
                    "kind": "signal",
                    "attempts": 1,
                    "next_retry_at_ms": 123,
                }
            },
        }

        with tempfile.TemporaryDirectory() as directory:
            state_file = Path(directory) / "follow_state.json"
            with patch.object(app, "FOLLOW_STATE_FILE", state_file):
                self.window._save_follow_state(context)
                loaded = self.window._load_follow_state()

        self.assertEqual(len(loaded["pnl_orders"]), 1)
        self.assertEqual(loaded["pnl_orders"][0]["order_id"], "99")
        self.assertEqual(loaded["pnl_orders"][0]["order_status"], "FILLED")


if __name__ == "__main__":
    unittest.main()
