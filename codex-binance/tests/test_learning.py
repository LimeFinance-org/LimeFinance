import gzip
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from binance_bot.learning import OnlineLearner


def _record(timestamp: str, pnl: float, *, cycle_id: str, exit_count: int = 0) -> dict:
    actions = [
        {
            "type": "exit_evaluation",
            "submitted": True,
            "symbol": f"TEST{exit_count}USDT",
        }
        for _ in range(exit_count)
    ]
    return {
        "cycleId": cycle_id,
        "finishedAt": timestamp,
        "account": {"dailyRealizedPnl": pnl},
        "actions": actions,
    }


def _symbol_record(
    timestamp: str,
    pnl: float,
    by_symbol: dict[str, float],
    *,
    cycle_id: str,
    symbols: tuple[str, ...] = (),
) -> dict:
    return {
        "cycleId": cycle_id,
        "finishedAt": timestamp,
        "account": {
            "dailyRealizedPnl": pnl,
            "dailyRealizedPnlBySymbol": by_symbol,
        },
        "actions": [
            {"type": "exit_evaluation", "submitted": True, "symbol": symbol}
            for symbol in symbols
        ],
    }


class LearningTests(unittest.TestCase):
    def test_records_drop_market_snapshots_but_keep_learning_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cycles-2026-08-15.jsonl"
            record = self._atr_trade_record(
                "2026-08-15T00:01:00Z",
                1.0,
                cycle_id="compact",
                delta=1.0,
            )
            record["snapshots"] = [{"symbol": "BTCUSDT", "candles": [[1, 2, 3]]}]
            record["signals"] = [{"symbol": "BTCUSDT", "metadata": {"noise": "drop"}}]
            path.write_text(json.dumps(record) + "\n", encoding="utf-8")
            learner = OnlineLearner(
                Path(directory),
                enabled=True,
                base_min_signal_strength=0.5,
                min_samples=1,
                window_cycles=20,
            )
            compact = learner._records()[0]
            self.assertNotIn("snapshots", compact)
            self.assertNotIn("signals", compact)
            self.assertEqual(compact["cycleId"], "compact")
            self.assertEqual(compact["actions"][0]["execution"]["tradeAudit"]["status"], "filled")

    def test_gzip_archive_tail_is_cached_until_file_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cycles-2026-08-15.jsonl.gz"
            records = [
                _record(
                    f"2026-08-15T00:0{index}:00Z",
                    float(index),
                    cycle_id=f"cycle-{index}",
                )
                for index in range(3)
            ]
            with gzip.open(path, "wt", encoding="utf-8") as handle:
                for record in records:
                    handle.write(json.dumps(record) + "\n")
            learner = OnlineLearner(
                Path(directory),
                enabled=True,
                base_min_signal_strength=0.5,
                min_samples=1,
                window_cycles=20,
            )
            with patch("binance_bot.learning.gzip.open", wraps=gzip.open) as open_mock:
                first = learner._records()
                second = learner._records()
            self.assertEqual(open_mock.call_count, 1)
            self.assertEqual([item["cycleId"] for item in first], ["cycle-0", "cycle-1", "cycle-2"])
            self.assertEqual([item["cycleId"] for item in second], ["cycle-0", "cycle-1", "cycle-2"])

    @staticmethod
    def _atr_trade_record(timestamp: str, pnl: float, *, cycle_id: str, delta: float) -> dict:
        return {
            "cycleId": cycle_id,
            "finishedAt": timestamp,
            "account": {"dailyNetPnl": pnl},
            "actions": [
                {
                    "type": "exit_evaluation",
                    "submitted": True,
                    "symbol": "BTCUSDT",
                    "entrySignal": {
                        "metadata": {
                            "strategy": "atr_breakout",
                            "multiplier": 2.5,
                            "filterRatio": 1.0,
                            "atrStopMultiplier": 1.0,
                        }
                    },
                    "execution": {
                        "tradeAudit": {
                            "status": "filled",
                            "netTradePnlExcludingFunding": delta,
                        }
                    },
                }
            ],
        }

    def test_atr_tuning_tightens_only_after_attributable_losses(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cycles-2026-08-15.jsonl"
            records = [{"cycleId": "before", "finishedAt": "2026-08-15T00:00:00Z", "account": {"dailyNetPnl": 0.0}, "actions": []}]
            cumulative = 0.0
            for index in range(3):
                cumulative -= 1.0
                records.append(
                    self._atr_trade_record(
                        f"2026-08-15T00:0{index + 1}:00Z",
                        cumulative,
                        cycle_id=f"loss-{index}",
                        delta=-1.0,
                    )
                )
            path.write_text("\n".join(json.dumps(item) for item in records) + "\n", encoding="utf-8")
            policy = OnlineLearner(
                Path(directory),
                enabled=True,
                base_min_signal_strength=0.5,
                min_samples=3,
                window_cycles=20,
                max_threshold_add=0.1,
                min_allocation_scale=0.25,
                atr_tuning_enabled=True,
                atr_min_samples=3,
                base_atr_multiplier=2.5,
                base_atr_filter_ratio=1.0,
                base_atr_stop_multiplier=1.0,
            ).policy()
            self.assertEqual(policy.atr_tuning_sample_count, 3)
            self.assertEqual(policy.atr_multiplier, 2.75)
            self.assertEqual(policy.atr_filter_ratio, 0.95)
            self.assertEqual(policy.atr_stop_multiplier, 0.75)

    def test_atr_tuning_positive_window_keeps_baseline(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cycles-2026-08-15.jsonl"
            records = [{"cycleId": "before", "finishedAt": "2026-08-15T00:00:00Z", "account": {"dailyNetPnl": 0.0}, "actions": []}]
            cumulative = 0.0
            for index in range(3):
                cumulative += 1.0
                records.append(
                    self._atr_trade_record(
                        f"2026-08-15T00:0{index + 1}:00Z",
                        cumulative,
                        cycle_id=f"win-{index}",
                        delta=1.0,
                    )
                )
            path.write_text("\n".join(json.dumps(item) for item in records) + "\n", encoding="utf-8")
            policy = OnlineLearner(
                Path(directory),
                enabled=True,
                base_min_signal_strength=0.5,
                min_samples=3,
                window_cycles=20,
                atr_tuning_enabled=True,
                atr_min_samples=3,
                base_atr_multiplier=2.5,
                base_atr_filter_ratio=1.0,
                base_atr_stop_multiplier=1.0,
            ).policy()
            self.assertEqual(policy.atr_tuning_sample_count, 3)
            self.assertEqual(policy.atr_multiplier, 2.5)
            self.assertEqual(policy.atr_filter_ratio, 1.0)
            self.assertEqual(policy.atr_stop_multiplier, 1.0)

    def test_negative_symbol_history_tightens_only_that_symbol(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cycles-2026-08-15.jsonl"
            records = [
                _symbol_record("2026-08-15T00:00:00Z", 0.0, {}, cycle_id="before"),
                _symbol_record(
                    "2026-08-15T00:01:00Z",
                    -0.2,
                    {"BADUSDT": -0.2, "GOODUSDT": 0.2},
                    cycle_id="bad-1",
                    symbols=("BADUSDT",),
                ),
                _symbol_record(
                    "2026-08-15T00:02:00Z",
                    -0.4,
                    {"BADUSDT": -0.4, "GOODUSDT": 0.4},
                    cycle_id="bad-2",
                    symbols=("BADUSDT",),
                ),
            ]
            path.write_text("\n".join(json.dumps(item) for item in records) + "\n", encoding="utf-8")
            policy = OnlineLearner(
                Path(directory),
                enabled=True,
                base_min_signal_strength=0.5,
                min_samples=2,
                window_cycles=20,
                max_threshold_add=0.1,
                min_allocation_scale=0.25,
            ).policy()
            self.assertEqual(policy.symbol_thresholds, {"BADUSDT": 0.6})

    def test_invalid_symbol_history_does_not_create_symbol_threshold(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cycles-2026-08-15.jsonl"
            records = [
                _symbol_record("2026-08-15T00:00:00Z", 0.0, {}, cycle_id="before"),
                _symbol_record(
                    "2026-08-15T00:01:00Z",
                    -0.2,
                    {"龙虾USDT": -0.2},
                    cycle_id="invalid-1",
                    symbols=("龙虾USDT",),
                ),
                _symbol_record(
                    "2026-08-15T00:02:00Z",
                    -0.4,
                    {"龙虾USDT": -0.4},
                    cycle_id="invalid-2",
                    symbols=("龙虾USDT",),
                ),
            ]
            path.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n", encoding="utf-8")
            policy = OnlineLearner(
                Path(directory),
                enabled=True,
                base_min_signal_strength=0.5,
                min_samples=2,
                window_cycles=20,
                max_threshold_add=0.1,
                min_allocation_scale=0.25,
            ).policy()
            self.assertEqual(policy.symbol_thresholds, {})

    def test_symbol_map_does_not_assign_other_symbol_profit_to_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cycles-2026-08-15.jsonl"
            records = [
                _symbol_record("2026-08-15T00:00:00Z", 0.0, {}, cycle_id="before"),
                _symbol_record("2026-08-15T00:01:00Z", 0.0, {}, cycle_id="exit", symbols=("BTCUSDT",)),
                _symbol_record(
                    "2026-08-15T00:02:00Z",
                    8.0,
                    {"BTCUSDT": -2.0, "ETHUSDT": 10.0},
                    cycle_id="income",
                ),
            ]
            path.write_text("\n".join(json.dumps(item) for item in records) + "\n", encoding="utf-8")
            learner = OnlineLearner(
                Path(directory),
                enabled=True,
                base_min_signal_strength=0.5,
                min_samples=1,
                window_cycles=20,
                max_threshold_add=0.1,
                min_allocation_scale=0.25,
            )
            samples = learner._samples(learner._records())
            self.assertEqual(len(samples), 1)
            self.assertEqual(samples[0].symbol, "BTCUSDT")
            self.assertEqual(samples[0].realized_pnl_delta, -2.0)

    def test_net_symbol_map_includes_fees_and_funding_before_learning(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cycles-2026-08-15.jsonl"
            records = [
                {
                    "cycleId": "before",
                    "finishedAt": "2026-08-15T00:00:00Z",
                    "account": {
                        "dailyRealizedPnl": 0.0,
                        "dailyNetPnlBySymbol": {"BTCUSDT": 0.0},
                    },
                    "actions": [],
                },
                {
                    "cycleId": "exit",
                    "finishedAt": "2026-08-15T00:01:00Z",
                    "account": {
                        "dailyRealizedPnl": 0.2,
                        "dailyNetPnlBySymbol": {"BTCUSDT": -0.05},
                    },
                    "actions": [
                        {"type": "exit_evaluation", "submitted": True, "symbol": "BTCUSDT"}
                    ],
                },
            ]
            path.write_text("\n".join(json.dumps(item) for item in records) + "\n", encoding="utf-8")
            learner = OnlineLearner(
                Path(directory),
                enabled=True,
                base_min_signal_strength=0.5,
                min_samples=1,
                window_cycles=20,
                max_threshold_add=0.1,
                min_allocation_scale=0.25,
            )
            samples = learner._samples(learner._records())
            self.assertEqual(len(samples), 1)
            self.assertEqual(samples[0].symbol, "BTCUSDT")
            self.assertAlmostEqual(samples[0].realized_pnl_delta, -0.05)

    def test_trade_audit_is_preferred_and_funding_delta_is_added_once(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cycles-2026-08-15.jsonl"
            records = [
                {
                    "cycleId": "before",
                    "finishedAt": "2026-08-15T00:00:00Z",
                    "account": {
                        "dailyNetPnl": 0.0,
                        "dailyNetPnlBySymbol": {"BTCUSDT": 0.0},
                        "dailyFundingFeeBySymbol": {"BTCUSDT": 0.0},
                    },
                    "actions": [],
                },
                {
                    "cycleId": "close",
                    "finishedAt": "2026-08-15T00:01:00Z",
                    "account": {
                        "dailyNetPnl": 0.5,
                        "dailyNetPnlBySymbol": {"BTCUSDT": 0.5},
                        "dailyFundingFeeBySymbol": {"BTCUSDT": -0.02},
                    },
                    "actions": [
                        {
                            "type": "exit_evaluation",
                            "submitted": True,
                            "symbol": "BTCUSDT",
                            "execution": {
                                "status": "FILLED",
                                "tradeAudit": {
                                    "status": "filled",
                                    "netTradePnlExcludingFunding": "1.46",
                                },
                            },
                        }
                    ],
                },
            ]
            path.write_text("\n".join(json.dumps(item) for item in records) + "\n", encoding="utf-8")
            learner = OnlineLearner(
                Path(directory),
                enabled=True,
                base_min_signal_strength=0.5,
                min_samples=1,
                window_cycles=20,
                max_threshold_add=0.1,
                min_allocation_scale=0.25,
            )
            samples = learner._samples(learner._records())
            self.assertEqual(len(samples), 1)
            self.assertEqual(samples[0].symbol, "BTCUSDT")
            self.assertAlmostEqual(samples[0].realized_pnl_delta, 1.44)

    def test_direct_audit_and_later_position_observation_are_not_double_counted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cycles-2026-08-15.jsonl"
            records = [
                {
                    "cycleId": "before",
                    "finishedAt": "2026-08-15T00:00:00Z",
                    "account": {
                        "dailyNetPnl": 0.0,
                        "dailyNetPnlBySymbol": {"BTCUSDT": 0.0},
                        "dailyFundingFeeBySymbol": {"BTCUSDT": 0.0},
                    },
                    "actions": [],
                },
                {
                    "cycleId": "close",
                    "finishedAt": "2026-08-15T00:01:00Z",
                    "account": {
                        # The income endpoint can lag the user-trade audit.
                        "dailyNetPnl": 0.0,
                        "dailyNetPnlBySymbol": {"BTCUSDT": 0.0},
                        "dailyFundingFeeBySymbol": {"BTCUSDT": 0.0},
                    },
                    "actions": [
                        {
                            "type": "exit_evaluation",
                            "submitted": True,
                            "symbol": "BTCUSDT",
                            "execution": {
                                "status": "FILLED",
                                "tradeAudit": {
                                    "status": "filled",
                                    "netTradePnlExcludingFunding": "1.0",
                                },
                            },
                        }
                    ],
                },
                {
                    "cycleId": "observed",
                    "finishedAt": "2026-08-15T00:02:00Z",
                    "account": {
                        "dailyNetPnl": 1.0,
                        "dailyNetPnlBySymbol": {"BTCUSDT": 1.0},
                        "dailyFundingFeeBySymbol": {"BTCUSDT": 0.0},
                    },
                    "actions": [
                        {
                            "type": "managed_position_closed_observation",
                            "observed": True,
                            "symbol": "BTCUSDT",
                            "observationPnlDelta": 1.0,
                        }
                    ],
                },
            ]
            path.write_text("\n".join(json.dumps(item) for item in records) + "\n", encoding="utf-8")
            learner = OnlineLearner(
                Path(directory),
                enabled=True,
                base_min_signal_strength=0.5,
                min_samples=1,
                window_cycles=20,
                max_threshold_add=0.1,
                min_allocation_scale=0.25,
            )
            samples = learner._samples(learner._records())
            self.assertEqual(len(samples), 1)
            self.assertEqual(samples[0].symbol, "BTCUSDT")
            self.assertAlmostEqual(samples[0].realized_pnl_delta, 1.0)

    def test_exchange_side_observation_delta_becomes_symbol_sample(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cycles-2026-08-15.jsonl"
            records = [
                {
                    "cycleId": "before",
                    "finishedAt": "2026-08-15T00:00:00Z",
                    "account": {
                        "dailyNetPnl": 0.0,
                        "dailyNetPnlBySymbol": {"BTCUSDT": 0.0},
                    },
                    "actions": [],
                },
                {
                    "cycleId": "stop-close",
                    "finishedAt": "2026-08-15T00:01:00Z",
                    "account": {
                        # The cumulative income map may lag or omit the
                        # triggered Algo close; the runner's entry-baseline
                        # attribution is the close-scoped value to learn from.
                        "dailyNetPnl": -1.2,
                        "dailyNetPnlBySymbol": {"BTCUSDT": -1.2},
                    },
                    "actions": [
                        {
                            "type": "managed_position_closed_observation",
                            "observed": True,
                            "symbol": "BTCUSDT",
                            "correlatedExitEvaluation": False,
                            "observationPnlDelta": -1.2,
                            "pnlBasis": "dailyNetPnlBySymbol_since_entry",
                        }
                    ],
                },
            ]
            path.write_text("\n".join(json.dumps(item) for item in records) + "\n", encoding="utf-8")
            learner = OnlineLearner(
                Path(directory),
                enabled=True,
                base_min_signal_strength=0.5,
                min_samples=1,
                window_cycles=20,
                max_threshold_add=0.1,
                min_allocation_scale=0.25,
            )
            samples = learner._samples(learner._records())
            self.assertEqual(len(samples), 1)
            self.assertEqual(samples[0].symbol, "BTCUSDT")
            self.assertAlmostEqual(samples[0].realized_pnl_delta, -1.2)

    def test_scalar_fallback_adds_commission_and_funding(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cycles-2026-08-15.jsonl"
            records = [
                {
                    "cycleId": "before",
                    "finishedAt": "2026-08-15T00:00:00Z",
                    "account": {
                        "dailyRealizedPnl": 0.0,
                        "dailyFundingFee": 0.0,
                        "dailyCommission": 0.0,
                    },
                    "actions": [],
                },
                {
                    "cycleId": "exit",
                    "finishedAt": "2026-08-15T00:01:00Z",
                    "account": {
                        "dailyRealizedPnl": 0.2,
                        "dailyFundingFee": -0.01,
                        "dailyCommission": -0.25,
                    },
                    "actions": [
                        {"type": "exit_evaluation", "submitted": True, "symbol": "BTCUSDT"}
                    ],
                },
            ]
            path.write_text("\n".join(json.dumps(item) for item in records) + "\n", encoding="utf-8")
            learner = OnlineLearner(
                Path(directory),
                enabled=True,
                base_min_signal_strength=0.5,
                min_samples=1,
                window_cycles=20,
                max_threshold_add=0.1,
                min_allocation_scale=0.25,
            )
            samples = learner._samples(learner._records())
            self.assertEqual(len(samples), 1)
            self.assertAlmostEqual(samples[0].realized_pnl_delta, -0.06)

    def test_delayed_realized_pnl_is_attributed_to_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cycles-2026-08-15.jsonl"
            records = [
                _record("2026-08-15T00:00:00Z", 0.0, cycle_id="before"),
                _record("2026-08-15T00:01:00Z", 0.0, cycle_id="exit" , exit_count=1),
                _record("2026-08-15T00:02:00Z", -2.0, cycle_id="income"),
            ]
            path.write_text("\n".join(json.dumps(item) for item in records) + "\n", encoding="utf-8")
            learner = OnlineLearner(
                Path(directory),
                enabled=True,
                base_min_signal_strength=0.5,
                min_samples=1,
                window_cycles=20,
                max_threshold_add=0.1,
                min_allocation_scale=0.25,
            )
            samples = learner._samples(learner._records())
            self.assertEqual(len(samples), 1)
            self.assertEqual(samples[0].cycle_id, "exit")
            self.assertEqual(samples[0].realized_pnl_delta, -2.0)

    def test_delayed_and_new_exit_in_same_cycle_are_not_double_counted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cycles-2026-08-15.jsonl"
            records = [
                _record("2026-08-15T00:00:00Z", 0.0, cycle_id="before"),
                _record("2026-08-15T00:01:00Z", 0.0, cycle_id="exit-a", exit_count=1),
                _record("2026-08-15T00:02:00Z", -1.0, cycle_id="exit-b", exit_count=1),
                _record("2026-08-15T00:03:00Z", -2.0, cycle_id="income-b"),
            ]
            path.write_text("\n".join(json.dumps(item) for item in records) + "\n", encoding="utf-8")
            learner = OnlineLearner(
                Path(directory),
                enabled=True,
                base_min_signal_strength=0.5,
                min_samples=1,
                window_cycles=20,
                max_threshold_add=0.1,
                min_allocation_scale=0.25,
            )
            samples = learner._samples(learner._records())
            self.assertEqual(len(samples), 2)
            self.assertEqual([sample.realized_pnl_delta for sample in samples], [-1.0, -1.0])

    def test_learning_is_neutral_until_minimum_samples(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cycles-2026-08-15.jsonl"
            records = [
                _record("2026-08-15T00:00:00Z", 0.0, cycle_id="before"),
                _record("2026-08-15T00:01:00Z", 0.0, cycle_id="exit", exit_count=1),
                _record("2026-08-15T00:02:00Z", -1.0, cycle_id="income"),
            ]
            path.write_text("\n".join(json.dumps(item) for item in records) + "\n", encoding="utf-8")
            policy = OnlineLearner(
                Path(directory),
                enabled=True,
                base_min_signal_strength=0.5,
                min_samples=2,
                window_cycles=20,
                max_threshold_add=0.1,
                min_allocation_scale=0.25,
            ).policy()
            self.assertEqual(policy.confidence, "insufficient_data")
            self.assertEqual(policy.min_signal_strength, 0.5)
            self.assertEqual(policy.allocation_scale, 1.0)

    def test_losses_tighten_gate_without_increasing_risk(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cycles-2026-08-15.jsonl"
            records = [_record("2026-08-15T00:00:00Z", 0.0, cycle_id="before")]
            pnl = 0.0
            for index in range(3):
                timestamp = f"2026-08-15T00:{index * 2 + 1:02d}:00Z"
                records.append(_record(timestamp, pnl, cycle_id=f"exit-{index}", exit_count=1))
                pnl -= 1.0
                records.append(_record(f"2026-08-15T00:{index * 2 + 2:02d}:00Z", pnl, cycle_id=f"income-{index}"))
            path.write_text("\n".join(json.dumps(item) for item in records) + "\n", encoding="utf-8")
            policy = OnlineLearner(
                Path(directory),
                enabled=True,
                base_min_signal_strength=0.5,
                min_samples=3,
                window_cycles=20,
                max_threshold_add=0.1,
                min_allocation_scale=0.25,
            ).policy()
            self.assertEqual(policy.confidence, "protective")
            self.assertEqual(policy.min_signal_strength, 0.6)
            self.assertEqual(policy.allocation_scale, 0.25)

    def test_cautious_negative_window_filters_marginal_votes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cycles-2026-08-15.jsonl"
            records = [_record("2026-08-15T00:00:00Z", 0.0, cycle_id="before")]
            pnl = 0.0
            outcomes = (-1.0, -0.5, 1.0, -0.25, -0.1)
            for index, delta in enumerate(outcomes):
                records.append(_record(f"2026-08-15T00:{index * 2 + 1:02d}:00Z", pnl, cycle_id=f"exit-{index}", exit_count=1))
                pnl += delta
                records.append(_record(f"2026-08-15T00:{index * 2 + 2:02d}:00Z", pnl, cycle_id=f"income-{index}"))
            path.write_text("\n".join(json.dumps(item) for item in records) + "\n", encoding="utf-8")
            policy = OnlineLearner(
                Path(directory),
                enabled=True,
                base_min_signal_strength=0.5,
                min_samples=3,
                window_cycles=20,
                max_threshold_add=0.1,
                min_allocation_scale=0.25,
            ).policy()
            self.assertEqual(policy.confidence, "cautious")
            self.assertEqual(policy.min_signal_strength, 0.6)
            self.assertEqual(policy.allocation_scale, 0.25)

    def test_records_include_compressed_cycle_archives(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cycles-2026-08-15.jsonl.gz"
            records = [
                {"cycleId": "compressed", "finishedAt": "2026-08-15T00:00:00Z", "account": {}}
            ]
            with gzip.open(path, "wt", encoding="utf-8") as handle:
                handle.write("\n".join(json.dumps(item) for item in records) + "\n")
            learner = OnlineLearner(
                Path(directory),
                enabled=True,
                base_min_signal_strength=0.5,
                min_samples=1,
                window_cycles=20,
                max_threshold_add=0.1,
                min_allocation_scale=0.25,
            )
            loaded = learner._records()
            self.assertEqual([item["cycleId"] for item in loaded], ["compressed"])

    def test_records_are_bounded_to_the_learning_window(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cycles-2026-08-15.jsonl"
            path.write_text(
                "".join(
                    json.dumps(
                        {
                            "cycleId": str(index),
                            "finishedAt": f"2026-08-15T00:{index // 60:02d}:{index % 60:02d}Z",
                            "account": {},
                        }
                    )
                    + "\n"
                    for index in range(2000)
                ),
                encoding="utf-8",
            )
            learner = OnlineLearner(
                Path(directory),
                enabled=True,
                base_min_signal_strength=0.5,
                min_samples=1,
                window_cycles=5,
            )
            loaded = learner._records()
            self.assertEqual(len(loaded), 6)
            self.assertEqual([item["cycleId"] for item in loaded], ["1994", "1995", "1996", "1997", "1998", "1999"])


if __name__ == "__main__":
    unittest.main()
