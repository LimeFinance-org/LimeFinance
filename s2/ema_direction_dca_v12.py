#!/usr/bin/env python3
"""EMA direction gate plus five-level conditional DCA.

The large direction is deliberately separated from the sensitive entry:

* 15m EMA34/60/80/200 state supplies the direction gate;
* a completed 5m rolling top/bottom touch supplies the initial pullback entry;
* while a position is open, a supplement is allowed only when the 15m EMA
  gate still has the original side and the next adverse grid level was
  touched by the completed candle;
* all supplements execute at the next open, with correct 6/6/9/13.5/20.25/
  30.375U notional sizing, fees, slippage, gap handling and stop-before-target.

The run is intentionally limited to a deterministic 30-symbol subset first.
No forward result is used to choose parameters.  A full-universe run should
only be started after the 30-symbol frozen forward gate passes.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

import dca_signal_research as base
import top_bottom_mid_v8 as channel


ROOT = Path(__file__).resolve().parent
OUT = ROOT / "results_ema_dca_v12_30"
EXEC_TF = "5m"
DEV_FRACTION = 0.50
MIN_ACTUAL_RATE = 50.0

# The list is fixed before the data result is inspected.  All five-add
# variants have room for their advertised five levels before their stop.
DCA_CONFIGS: tuple[dict[str, Any], ...] = (
    {"name": "a5_i2_m1.2_tp1_sl12", "interval_pct": 0.02, "multiplier": 1.2, "max_adds": 5, "tp_pct": 0.01, "stop_pct": 0.12, "hold_hours": 48, "opposite_bars": 2},
    {"name": "a5_i3_m1.2_tp1_sl20", "interval_pct": 0.03, "multiplier": 1.2, "max_adds": 5, "tp_pct": 0.01, "stop_pct": 0.20, "hold_hours": 48, "opposite_bars": 2},
    {"name": "a5_i3_m1.5_tp1_sl20", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 5, "tp_pct": 0.01, "stop_pct": 0.20, "hold_hours": 48, "opposite_bars": 2},
    {"name": "a5_i3_m1.2_tp3_sl20", "interval_pct": 0.03, "multiplier": 1.2, "max_adds": 5, "tp_pct": 0.03, "stop_pct": 0.20, "hold_hours": 48, "opposite_bars": 2},
    {"name": "a5_i4_m1.5_tp3_sl24", "interval_pct": 0.04, "multiplier": 1.5, "max_adds": 5, "tp_pct": 0.03, "stop_pct": 0.24, "hold_hours": 48, "opposite_bars": 2},
    {"name": "a5_i3_m1.5_tp5_sl24", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 5, "tp_pct": 0.05, "stop_pct": 0.24, "hold_hours": 48, "opposite_bars": 2},
    {"name": "a1_i3_m1.2_tp3_sl10_control", "interval_pct": 0.03, "multiplier": 1.2, "max_adds": 1, "tp_pct": 0.03, "stop_pct": 0.10, "hold_hours": 48, "opposite_bars": 2},
    {"name": "noadd_tp3_sl10_control", "interval_pct": 0.03, "multiplier": 1.2, "max_adds": 0, "tp_pct": 0.03, "stop_pct": 0.10, "hold_hours": 48, "opposite_bars": 2},
)

# Entry candidates are fixed EMA regimes plus a small sensitive-channel set.
ENTRY_SPECS: tuple[dict[str, Any], ...] = (
    {"name": "w96_strict15", "window": 96, "touch": 0.005, "trend": "strict15", "confirm": False},
    {"name": "w96_strict15_confirm", "window": 96, "touch": 0.005, "trend": "strict15", "confirm": True},
    {"name": "w96_relaxed15", "window": 96, "touch": 0.005, "trend": "relaxed15", "confirm": False},
    {"name": "w288_strict15", "window": 288, "touch": 0.005, "trend": "strict15", "confirm": False},
    {"name": "w288_relaxed15", "window": 288, "touch": 0.005, "trend": "relaxed15", "confirm": False},
    {"name": "w576_strict15", "window": 576, "touch": 0.005, "trend": "strict15", "confirm": False},
)


def ema_gate(market: dict[str, np.ndarray], trend: str) -> np.ndarray:
    """Return +1/-1 only when the chosen higher-timeframe direction agrees."""
    if trend == "strict15":
        long_ok = market["15m_strict_long"]
        short_ok = market["15m_strict_short"]
    elif trend == "relaxed15":
        long_ok = market["15m_relaxed_long"]
        short_ok = market["15m_relaxed_short"]
    else:
        raise ValueError(trend)
    result = np.zeros(len(market["close"]), dtype=np.int8)
    result[long_ok & ~short_ok & market["valid"]] = 1
    result[short_ok & ~long_ok & market["valid"]] = -1
    return result


def entry_signal(market: dict[str, np.ndarray], spec: dict[str, Any]) -> np.ndarray:
    signal, _ = channel.reversal_signal(
        market,
        int(spec["window"]),
        float(spec["touch"]),
        str(spec["trend"]),
        bool(spec["confirm"]),
    )
    # The channel function already uses the same EMA direction for the entry.
    # Keep this explicit so the add gate and entry gate cannot diverge by
    # accident in a future edit.
    gate = ema_gate(market, str(spec["trend"]))
    signal[(signal != 0) & (signal != gate)] = 0
    return signal


def annotate(trades: list[dict[str, Any]], n: int, name: str) -> list[dict[str, Any]]:
    output = base.add_trade_metadata(trades, EXEC_TF, name)
    for trade in output:
        trade["entry_phase"] = float(trade["entry_index"]) / max(n, 1)
        trade["exit_phase"] = float(trade["exit_index"]) / max(n, 1)
    return output


def ladder_theory(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Exact friction-aware result if target is reached after each level.

    This is not a market backtest: it isolates the user's claim by assuming
    fills exactly at the grid prices and then exiting at TP from the weighted
    average.  It shows why reaching TP after a fill is profitable, while not
    showing the probability of reaching TP before a stop.
    """
    side = 1
    initial_raw = 1.0
    interval = float(config["interval_pct"])
    multiplier = float(config["multiplier"])
    tp = float(config["tp_pct"])
    rows: list[dict[str, Any]] = []
    qty = cost = entry_fees = 0.0
    for level in range(6):
        notional = base.INITIAL_NOTIONAL * (multiplier ** max(level - 1, 0))
        raw = initial_raw * (1.0 - interval * level)
        exec_price = base.entry_exec_price(raw, side)
        fill_qty = notional / max(raw, 1e-12)
        qty += fill_qty
        cost += exec_price * fill_qty
        entry_fees += base.FEE_SIDE * abs(exec_price * fill_qty)
        average = cost / max(qty, 1e-12)
        target_raw = average * (1.0 + tp)
        exit_price = base.exit_exec_price(target_raw, side)
        gross = side * (exit_price * qty - cost)
        exit_fee = base.FEE_SIDE * abs(exit_price * qty)
        net = gross - entry_fees - exit_fee
        rows.append({
            "level": level,
            "fill_notional_usdt": notional,
            "grid_price_pct_from_initial": -100.0 * interval * level,
            "total_notional_usdt": cost,
            "weighted_average_price": average,
            "target_price_pct_from_initial": 100.0 * (target_raw / initial_raw - 1.0),
            "net_if_target_hit_usdt": net,
        })
    return rows


def candidate_rows(entry_specs: tuple[dict[str, Any], ...]) -> list[dict[str, Any]]:
    result = []
    for entry in entry_specs:
        for dca in DCA_CONFIGS:
            result.append({
                "name": f"{entry['name']}_{dca['name']}",
                "entry": dict(entry),
                "dca": dict(dca),
            })
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()
    out = args.out if args.out.is_absolute() else (Path.cwd() / args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    all_symbols = base.common_symbols()
    symbols = list(all_symbols)
    if 0 < args.limit < len(symbols):
        positions = np.linspace(0, len(symbols) - 1, args.limit, dtype=int)
        symbols = [symbols[int(p)] for p in positions]
    candidates = candidate_rows(ENTRY_SPECS)
    trades_by_name = {item["name"]: [] for item in candidates}
    raw_signals_by_name = {item["name"]: 0 for item in candidates}
    dev_days = 0.0

    for count, symbol in enumerate(symbols, start=1):
        market = base.load_market(symbol, EXEC_TF)
        n = len(market["close"])
        dev_end = int(n * DEV_FRACTION)
        dev_start = int(n * 0.20)
        dev_days += (dev_end - dev_start) * base.TF_MINUTES[EXEC_TF] / 1440.0
        signals: dict[str, np.ndarray] = {}
        add_gates: dict[str, np.ndarray] = {}
        for spec in ENTRY_SPECS:
            signals[spec["name"]] = entry_signal(market, spec)
            add_gates[spec["name"]] = ema_gate(market, str(spec["trend"]))

        entry_columns: list[np.ndarray] = []
        add_columns: list[np.ndarray] = []
        configs: list[dict[str, Any]] = []
        for item in candidates:
            entry_name = str(item["entry"]["name"])
            entry_columns.append(signals[entry_name])
            add_columns.append(add_gates[entry_name])
            raw_signals_by_name[item["name"]] += int(np.count_nonzero(signals[entry_name][dev_start:dev_end]))
            config = dict(item["dca"])
            config["name"] = item["name"]
            configs.append(config)
        batch = base.simulate_symbol_batch(
            symbol,
            market,
            np.column_stack(entry_columns),
            configs,
            0,
            dev_end,
            add_signal=np.column_stack(add_columns),
            strict_pending_add=True,
        )
        for item in candidates:
            name = item["name"]
            trades_by_name[name].extend(annotate(batch[name], n, name))
        if count % 10 == 0 or count == len(symbols):
            print(f"EMA+DCA development {count}/{len(symbols)}", flush=True)

    rows: list[dict[str, Any]] = []
    for item in candidates:
        name = item["name"]
        trades = trades_by_name[name]
        f1 = base.summarize_trades(trades, 0.20, 0.375)
        f2 = base.summarize_trades(trades, 0.375, 0.50)
        actual_entries = f1["trades"] + f2["trades"]
        actual_rate = 100.0 * actual_entries / max(dev_days, 1e-12)
        raw_rate = 100.0 * raw_signals_by_name[name] / max(dev_days, 1e-12)
        row: dict[str, Any] = {
            "candidate": name,
            "entry_name": item["entry"]["name"],
            "trend": item["entry"]["trend"],
            **{f"dca_{key}": value for key, value in item["dca"].items()},
            "mean_win_rate_pct": (f1["win_rate_pct"] + f2["win_rate_pct"]) / 2.0,
            "min_win_rate_pct": min(f1["win_rate_pct"], f2["win_rate_pct"]),
            "mean_net_pnl_usdt": (f1["net_pnl_usdt"] + f2["net_pnl_usdt"]) / 2.0,
            "min_net_pnl_usdt": min(f1["net_pnl_usdt"], f2["net_pnl_usdt"]),
            "mean_profit_factor": (f1["profit_factor"] + f2["profit_factor"]) / 2.0,
            "max_drawdown_usdt": max(f1["max_drawdown_usdt"], f2["max_drawdown_usdt"]),
            "mean_completed_trades": (f1["trades"] + f2["trades"]) / 2.0,
            "mean_adds": (f1["avg_adds"] + f2["avg_adds"]) / 2.0,
            "max_adds_observed": max(f1["max_adds"], f2["max_adds"]),
            "actual_entries_per_100_coin_day": actual_rate,
            "raw_triggers_per_100_coin_day": raw_rate,
            "frequency_ok": actual_rate >= MIN_ACTUAL_RATE,
            "raw_signal_ok": raw_rate >= MIN_ACTUAL_RATE,
            "accuracy_ok": min(f1["win_rate_pct"], f2["win_rate_pct"]) >= 70.0,
            "positive_ok": min(f1["net_pnl_usdt"], f2["net_pnl_usdt"]) > 0.0,
        }
        row["robust_score"] = float(row["min_net_pnl_usdt"] - 0.25 * row["max_drawdown_usdt"] + 0.02 * (row["min_win_rate_pct"] - 70.0))
        rows.append(row)
    table = pd.DataFrame(rows)
    eligible = table[table.frequency_ok & table.raw_signal_ok]
    feasible = eligible[eligible.accuracy_ok & eligible.positive_ok]
    if feasible.empty:
        feasible = eligible[eligible.positive_ok]
    if feasible.empty:
        feasible = eligible if not eligible.empty else table
    selected_row = feasible.sort_values(["robust_score", "min_net_pnl_usdt", "min_win_rate_pct"], ascending=False, kind="stable").iloc[0]
    selected_name = str(selected_row["candidate"])
    table["selected_for_forward"] = table["candidate"] == selected_name
    table.to_csv(out / "development_candidates.csv", index=False)
    selected = next(item for item in candidates if item["name"] == selected_name)

    forward_trades: list[dict[str, Any]] = []
    forward_raw_signals = 0
    forward_correct = 0
    for count, symbol in enumerate(symbols, start=1):
        market = base.load_market(symbol, EXEC_TF)
        n = len(market["close"])
        start = int(n * DEV_FRACTION)
        signal = entry_signal(market, selected["entry"])
        add = ema_gate(market, str(selected["entry"]["trend"]))
        stats = base.signal_stats(signal, market["close"], start, n, base.horizon_bars(EXEC_TF))
        forward_raw_signals += int(stats["signals"])
        forward_correct += int(stats["correct"])
        dca = dict(selected["dca"])
        batch = base.simulate_symbol_batch(symbol, market, signal, [dca], start, n, add_signal=add, strict_pending_add=True)
        forward_trades.extend(annotate(batch[dca["name"]], n, selected_name))
        if count % 10 == 0 or count == len(symbols):
            print(f"EMA+DCA forward {count}/{len(symbols)}", flush=True)
    forward = base.summarize_trades(forward_trades, 0.50, 1.0)
    forward_days = sum((len(base.read_frame(symbol, EXEC_TF)) * base.TF_MINUTES[EXEC_TF] / 1440.0) * 0.50 for symbol in symbols)
    forward["raw_signal_count"] = forward_raw_signals
    forward["raw_signal_accuracy_pct"] = 100.0 * forward_correct / max(forward_raw_signals, 1)
    forward["raw_triggers_per_100_coin_day"] = 100.0 * forward_raw_signals / max(forward_days, 1e-12)
    forward["actual_entries_per_100_coin_day"] = 100.0 * forward["trades"] / max(forward_days, 1e-12)

    theory = {config["name"]: ladder_theory(config) for config in DCA_CONFIGS}
    report = {
        "protocol": "EMA15 direction gate + rolling top/bottom 5m entry; development 20-50; frozen forward 50-100",
        "selected": selected,
        "development_selected_row": {key: (None if pd.isna(value) else value) for key, value in selected_row.to_dict().items()},
        "forward": forward,
        "ladder_theory": theory,
        "target_met": bool(
            selected_row.accuracy_ok
            and selected_row.positive_ok
            and forward["win_rate_pct"] >= 70.0
            and forward["net_pnl_usdt"] > 0.0
            and forward["actual_entries_per_100_coin_day"] >= MIN_ACTUAL_RATE
            and forward["raw_triggers_per_100_coin_day"] >= MIN_ACTUAL_RATE
        ),
        "real_orders_allowed": False,
        "capital_warning": "five adds require 85.125U gross notional per active symbol before fees/slippage; many symbols can overlap",
    }
    pd.DataFrame(forward_trades).to_csv(out / "forward_trades.csv", index=False)
    (out / "forward_summary.json").write_text(json.dumps(forward, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (out / "ladder_theory.json").write_text(json.dumps(theory, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (out / "V12_REPORT.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str), flush=True)


if __name__ == "__main__":
    main()
