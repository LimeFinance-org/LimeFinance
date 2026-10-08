#!/usr/bin/env python3
"""EMA direction plus rolling reversal with a separate macro exit signal.

V13 keeps the user's requested architecture explicit:

* 15m EMA34/60/80/200 determines the allowed direction;
* 5m rolling top/bottom reversal determines the entry;
* additions are only allowed while the 15m EMA direction agrees;
* optional opposite exits use the 15m EMA gate, not noisy 5m reversal signals;
* the first half is used for two development folds and the second half is
  frozen forward data.  Only the deterministic 30-symbol gate is run here.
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
from ema_direction_dca_v12 import annotate, ema_gate, ladder_theory


ROOT = Path(__file__).resolve().parent
OUT = ROOT / "results_ema_dca_v13_30"
EXEC_TF = "5m"
DEV_FRACTION = 0.50
FORWARD_END_FRACTION = 1.0
MIN_RATE = 50.0

# Fixed before the forward section is inspected.  The grid tests tail-risk,
# target size, add spacing and the noisy-signal exit separately.
DCA_CONFIGS: tuple[dict[str, Any], ...] = (
    {"name": "a5_i3_m1.5_tp1_sl20_noexit", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 5, "tp_pct": 0.01, "stop_pct": 0.20, "hold_hours": 48, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a5_i3_m1.5_tp1_sl20_h72_noexit", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 5, "tp_pct": 0.01, "stop_pct": 0.20, "hold_hours": 72, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a5_i3_m1.5_tp1_sl20_ema2", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 5, "tp_pct": 0.01, "stop_pct": 0.20, "hold_hours": 48, "opposite_bars": 2, "exit_mode": "ema"},
    {"name": "a5_i2_m1.2_tp1_sl12_noexit", "interval_pct": 0.02, "multiplier": 1.2, "max_adds": 5, "tp_pct": 0.01, "stop_pct": 0.12, "hold_hours": 48, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a5_i2_m1.2_tp3_sl12_noexit", "interval_pct": 0.02, "multiplier": 1.2, "max_adds": 5, "tp_pct": 0.03, "stop_pct": 0.12, "hold_hours": 48, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a5_i3_m1.2_tp3_sl15_noexit", "interval_pct": 0.03, "multiplier": 1.2, "max_adds": 5, "tp_pct": 0.03, "stop_pct": 0.15, "hold_hours": 48, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a5_i3_m1.5_tp3_sl15_noexit", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 5, "tp_pct": 0.03, "stop_pct": 0.15, "hold_hours": 48, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a5_i3_m1.5_tp5_sl20_noexit", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 5, "tp_pct": 0.05, "stop_pct": 0.20, "hold_hours": 48, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "a3_i3_m1.5_tp3_sl12_noexit", "interval_pct": 0.03, "multiplier": 1.5, "max_adds": 3, "tp_pct": 0.03, "stop_pct": 0.12, "hold_hours": 48, "opposite_bars": 0, "exit_mode": "none"},
    {"name": "noadd_tp3_sl10_ema2_control", "interval_pct": 0.03, "multiplier": 1.2, "max_adds": 0, "tp_pct": 0.03, "stop_pct": 0.10, "hold_hours": 48, "opposite_bars": 2, "exit_mode": "ema"},
)

ENTRY_SPECS: tuple[dict[str, Any], ...] = (
    {"name": "w96_relaxed15", "window": 96, "touch": 0.005, "trend": "relaxed15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.0},
    {"name": "w96_strict15", "window": 96, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.0},
    {"name": "w96_relaxed15_adx18", "window": 96, "touch": 0.005, "trend": "relaxed15", "confirm": False, "adx_min": 18.0, "spread_atr_min": 0.0},
    {"name": "w96_relaxed15_adx22", "window": 96, "touch": 0.005, "trend": "relaxed15", "confirm": False, "adx_min": 22.0, "spread_atr_min": 0.0},
    {"name": "w96_relaxed15_spread25", "window": 96, "touch": 0.005, "trend": "relaxed15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.25},
    {"name": "w96_strict15_confirm", "window": 96, "touch": 0.005, "trend": "strict15", "confirm": True, "adx_min": 0.0, "spread_atr_min": 0.0},
    {"name": "w288_relaxed15", "window": 288, "touch": 0.005, "trend": "relaxed15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.0},
    {"name": "w288_strict15", "window": 288, "touch": 0.005, "trend": "strict15", "confirm": False, "adx_min": 0.0, "spread_atr_min": 0.0},
)


def entry_signal(market: dict[str, np.ndarray], spec: dict[str, Any]) -> np.ndarray:
    signal, channel_target = channel.reversal_signal(
        market,
        int(spec["window"]),
        float(spec["touch"]),
        str(spec["trend"]),
        bool(spec["confirm"]),
    )
    gate = ema_gate(market, str(spec["trend"]))
    regime = np.ones(len(signal), dtype=bool)
    adx_min = float(spec.get("adx_min", 0.0))
    spread_atr_min = float(spec.get("spread_atr_min", 0.0))
    if adx_min > 0.0:
        regime &= market["15m_adx"] >= adx_min
    if spread_atr_min > 0.0:
        ratio = np.abs(market["15m_spread"]) / np.maximum(market["15m_atr_pct"], 1e-12)
        regime &= ratio >= spread_atr_min
    mid_min_pct = float(spec.get("mid_min_pct", 0.0))
    if mid_min_pct > 0.0:
        close = np.maximum(market["close"], 1e-12)
        room = np.where(
            signal == 1,
            channel_target / close - 1.0,
            np.where(signal == -1, close / np.maximum(channel_target, 1e-12) - 1.0, 0.0),
        )
        regime &= np.isfinite(channel_target) & (room >= mid_min_pct)
    output = np.zeros(len(signal), dtype=np.int8)
    valid = (signal != 0) & (signal == gate) & regime & market["valid"]
    output[valid] = signal[valid]
    return output


def candidate_rows() -> list[dict[str, Any]]:
    return [
        {"name": f"{entry['name']}_{dca['name']}", "entry": dict(entry), "dca": dict(dca)}
        for entry in ENTRY_SPECS
        for dca in DCA_CONFIGS
    ]


def exit_signal(market: dict[str, np.ndarray], entry: dict[str, Any], dca: dict[str, Any]) -> np.ndarray:
    if str(dca.get("exit_mode", "none")) == "ema":
        return ema_gate(market, str(entry["trend"]))
    return np.zeros(len(market["close"]), dtype=np.int8)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--selection-objective", choices=("robust", "mean_net", "per_trade"), default="robust")
    parser.add_argument("--fixed-candidate", type=str, default="")
    args = parser.parse_args()
    out = args.out if args.out.is_absolute() else (Path.cwd() / args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)

    symbols = base.common_symbols()
    if 0 < args.limit < len(symbols):
        positions = np.linspace(0, len(symbols) - 1, args.limit, dtype=int)
        symbols = [symbols[int(p)] for p in positions]
    all_candidates = candidate_rows()
    if args.fixed_candidate:
        candidates = [item for item in all_candidates if item["name"] == args.fixed_candidate]
        if not candidates:
            raise ValueError(f"unknown fixed candidate: {args.fixed_candidate}")
    else:
        candidates = all_candidates
    trades_by_name = {item["name"]: [] for item in candidates}
    raw_signals_by_name = {item["name"]: 0 for item in candidates}
    dev_days = 0.0

    for count, symbol in enumerate(symbols, start=1):
        market = base.load_market(symbol, EXEC_TF)
        n = len(market["close"])
        dev_end = int(n * DEV_FRACTION)
        dev_start = int(n * 0.20)
        dev_days += (dev_end - dev_start) * base.TF_MINUTES[EXEC_TF] / 1440.0
        signals = {spec["name"]: entry_signal(market, spec) for spec in ENTRY_SPECS}
        gates = {spec["name"]: ema_gate(market, str(spec["trend"])) for spec in ENTRY_SPECS}
        entry_columns: list[np.ndarray] = []
        add_columns: list[np.ndarray] = []
        exit_columns: list[np.ndarray] = []
        configs: list[dict[str, Any]] = []
        for item in candidates:
            entry_name = str(item["entry"]["name"])
            dca = dict(item["dca"])
            entry_columns.append(signals[entry_name])
            add_columns.append(gates[entry_name])
            exit_columns.append(exit_signal(market, item["entry"], dca))
            raw_signals_by_name[item["name"]] += int(np.count_nonzero(signals[entry_name][dev_start:dev_end]))
            dca["name"] = item["name"]
            configs.append(dca)
        batch = base.simulate_symbol_batch(
            symbol,
            market,
            np.column_stack(entry_columns),
            configs,
            0,
            dev_end,
            add_signal=np.column_stack(add_columns),
            exit_signal=np.column_stack(exit_columns),
            strict_pending_add=True,
        )
        for item in candidates:
            trades_by_name[item["name"]].extend(annotate(batch[item["name"]], n, item["name"]))
        if count % 10 == 0 or count == len(symbols):
            print(f"EMA+DCA V13 development {count}/{len(symbols)}", flush=True)

    rows: list[dict[str, Any]] = []
    for item in candidates:
        trades = trades_by_name[item["name"]]
        folds = [base.summarize_trades(trades, 0.20, 0.35), base.summarize_trades(trades, 0.35, 0.50)]
        min_wr = min(fold["win_rate_pct"] for fold in folds)
        min_net = min(fold["net_pnl_usdt"] for fold in folds)
        min_pf = min(fold["profit_factor"] for fold in folds)
        total_fold_trades = sum(int(fold["trades"]) for fold in folds)
        total_fold_net = sum(float(fold["net_pnl_usdt"]) for fold in folds)
        mean_pnl_per_trade = total_fold_net / max(total_fold_trades, 1)
        actual_rate = 100.0 * sum(fold["trades"] for fold in folds) / max(dev_days, 1e-12)
        raw_rate = 100.0 * raw_signals_by_name[item["name"]] / max(dev_days, 1e-12)
        row: dict[str, Any] = {
            "candidate": item["name"],
            "entry_name": item["entry"]["name"],
            "trend": item["entry"]["trend"],
            "adx_min": item["entry"]["adx_min"],
            "spread_atr_min": item["entry"]["spread_atr_min"],
            "mid_min_pct": item["entry"].get("mid_min_pct", 0.0),
            **{f"dca_{key}": value for key, value in item["dca"].items()},
            "mean_win_rate_pct": float(np.mean([fold["win_rate_pct"] for fold in folds])),
            "min_win_rate_pct": min_wr,
            "mean_net_pnl_usdt": float(np.mean([fold["net_pnl_usdt"] for fold in folds])),
            "min_net_pnl_usdt": min_net,
            "mean_profit_factor": float(np.mean([fold["profit_factor"] for fold in folds])),
            "min_profit_factor": min_pf,
            "max_drawdown_usdt": max(fold["max_drawdown_usdt"] for fold in folds),
            "mean_completed_trades": float(np.mean([fold["trades"] for fold in folds])),
            "mean_pnl_per_trade_usdt": mean_pnl_per_trade,
            "mean_return_per_trade_pct": 100.0 * mean_pnl_per_trade / max(base.INITIAL_NOTIONAL, 1e-12),
            "mean_adds": float(np.mean([fold["avg_adds"] for fold in folds])),
            "max_adds_observed": max(fold["max_adds"] for fold in folds),
            "actual_entries_per_100_coin_day": actual_rate,
            "raw_triggers_per_100_coin_day": raw_rate,
            "frequency_ok": actual_rate >= MIN_RATE,
            "raw_signal_ok": raw_rate >= MIN_RATE,
            "accuracy_ok": min_wr >= 70.0,
            "positive_ok": min_net > 0.0,
            "pf_ok": min_pf >= 1.0,
        }
        row["robust_score"] = float(min_net - 0.25 * row["max_drawdown_usdt"] + 0.02 * (min_wr - 70.0) + 0.5 * (min_pf - 1.0))
        rows.append(row)

    table = pd.DataFrame(rows)
    eligible = table[table.frequency_ok & table.raw_signal_ok]
    feasible = eligible[eligible.accuracy_ok & eligible.positive_ok & eligible.pf_ok]
    selection_fallback = "strict"
    if feasible.empty:
        feasible = eligible[eligible.accuracy_ok & eligible.positive_ok]
        selection_fallback = "positive"
    if feasible.empty:
        feasible = eligible if not eligible.empty else table
        selection_fallback = "frequency"
    if args.fixed_candidate:
        selected_row = table.iloc[0]
        selection_fallback = "fixed"
    elif args.selection_objective == "mean_net":
        selected_row = feasible.sort_values(["mean_net_pnl_usdt", "min_profit_factor", "min_win_rate_pct"], ascending=False, kind="stable").iloc[0]
    elif args.selection_objective == "per_trade":
        selected_row = feasible.sort_values(
            ["mean_pnl_per_trade_usdt", "min_profit_factor", "min_win_rate_pct", "actual_entries_per_100_coin_day"],
            ascending=False,
            kind="stable",
        ).iloc[0]
    else:
        selected_row = feasible.sort_values(["robust_score", "min_net_pnl_usdt", "min_win_rate_pct"], ascending=False, kind="stable").iloc[0]
    selected_name = str(selected_row["candidate"])
    table["selected_for_forward"] = table["candidate"] == selected_name
    table.to_csv(out / "development_candidates.csv", index=False)
    selected = next(item for item in candidates if item["name"] == selected_name)

    forward_end_fraction = float(FORWARD_END_FRACTION)
    forward_trades: list[dict[str, Any]] = []
    forward_raw_signals = 0
    forward_correct = 0
    if forward_end_fraction > DEV_FRACTION:
        for count, symbol in enumerate(symbols, start=1):
            market = base.load_market(symbol, EXEC_TF)
            n = len(market["close"])
            start = int(n * DEV_FRACTION)
            end = int(n * forward_end_fraction)
            signal = entry_signal(market, selected["entry"])
            add = ema_gate(market, str(selected["entry"]["trend"]))
            exit_ = exit_signal(market, selected["entry"], selected["dca"])
            stats = base.signal_stats(signal, market["close"], start, end, base.horizon_bars(EXEC_TF))
            forward_raw_signals += int(stats["signals"])
            forward_correct += int(stats["correct"])
            dca = dict(selected["dca"])
            batch = base.simulate_symbol_batch(
                symbol,
                market,
                signal,
                [dca],
                start,
                end,
                add_signal=add,
                exit_signal=exit_,
                strict_pending_add=True,
            )
            forward_trades.extend(annotate(batch[dca["name"]], n, selected_name))
            if count % 10 == 0 or count == len(symbols):
                print(f"EMA+DCA V13 forward {count}/{len(symbols)}", flush=True)

    if forward_end_fraction > DEV_FRACTION:
        forward = base.summarize_trades(forward_trades, DEV_FRACTION, forward_end_fraction)
        forward_days = sum((len(base.read_frame(symbol, EXEC_TF)) * base.TF_MINUTES[EXEC_TF] / 1440.0) * (forward_end_fraction - DEV_FRACTION) for symbol in symbols)
        forward["raw_signal_count"] = forward_raw_signals
        forward["raw_signal_accuracy_pct"] = 100.0 * forward_correct / max(forward_raw_signals, 1)
        forward["raw_triggers_per_100_coin_day"] = 100.0 * forward_raw_signals / max(forward_days, 1e-12)
        forward["actual_entries_per_100_coin_day"] = 100.0 * forward["trades"] / max(forward_days, 1e-12)
    else:
        forward = {"skipped": True, "reason": "FORWARD_END_FRACTION must be greater than DEV_FRACTION for a forward test"}
    theory = {config["name"]: ladder_theory(config) for config in DCA_CONFIGS}
    report = {
        "protocol": f"EMA15 direction + 5m rolling reversal entry + EMA-specific exit; development 20-50; forward 50-{forward_end_fraction:.0%}",
        "symbols_tested": len(symbols),
        "candidate_count": len(candidates),
        "selection_objective": args.selection_objective,
        "selection_fallback": selection_fallback,
        "selected": selected,
        "development_selected_row": {key: (None if pd.isna(value) else value) for key, value in selected_row.to_dict().items()},
        "forward": forward,
        "ladder_theory": theory,
        "target_met": bool(
            selected_row.accuracy_ok
            and selected_row.positive_ok
            and selected_row.pf_ok
            and not forward.get("skipped", False)
            and forward["win_rate_pct"] >= 70.0
            and forward["net_pnl_usdt"] > 0.0
            and forward["profit_factor"] > 1.0
            and forward["actual_entries_per_100_coin_day"] >= MIN_RATE
            and forward["raw_triggers_per_100_coin_day"] >= MIN_RATE
        ),
        "real_orders_allowed": False,
        "capital_warning": "five adds require 85.125U gross notional per active symbol before fees/slippage; many symbols can overlap",
    }
    pd.DataFrame(forward_trades).to_csv(out / "forward_trades.csv", index=False)
    (out / "forward_summary.json").write_text(json.dumps(forward, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (out / "ladder_theory.json").write_text(json.dumps(theory, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (out / "V13_REPORT.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str), flush=True)


if __name__ == "__main__":
    main()
