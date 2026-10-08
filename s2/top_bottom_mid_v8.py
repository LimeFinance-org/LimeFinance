#!/usr/bin/env python3
"""Fast, no-lookahead test of the rolling top/bottom reversal idea.

The user's percentile function is applied to the *previous* rolling window;
the current candle is never included in its own channel.  An entry is known at
the close of the touch/reversal candle and executes at the next open.  The
midline used as target is frozen from that signal candle, so it cannot drift
with future data.  This first pass intentionally has no DCA: it tests whether
the base reversal has edge before adding capital to adverse moves.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

import dca_signal_research as base


ROOT = Path(__file__).resolve().parent
OUT = ROOT / "results_top_bottom_v8_30"
EXEC_TF = "5m"
DEV = 0.50
WINDOWS = (96, 288, 576)
TOUCHES = (0.0, 0.005)
STOPS = (0.03, 0.05, 0.10)
TRENDS = ("relaxed15", "strict15")
CONFIRM = (False, True)


def rolling_channel(market: dict[str, np.ndarray], window: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    high = np.asarray(market["high"], dtype=float)
    low = np.asarray(market["low"], dtype=float)
    n = len(high)
    top = np.full(n, np.nan, dtype=float)
    bottom = np.full(n, np.nan, dtype=float)
    if n <= window:
        return top, bottom, (top + bottom) / 2.0
    highs = np.lib.stride_tricks.sliding_window_view(high, window)[:-1]
    lows = np.lib.stride_tricks.sliding_window_view(low, window)[:-1]
    take = max(1, int(np.floor(window * 0.10)))
    top_values = np.partition(highs, window - take, axis=1)[:, -take:]
    bottom_values = np.partition(lows, take - 1, axis=1)[:, :take]
    top[window:] = np.mean(top_values, axis=1)
    bottom[window:] = np.mean(bottom_values, axis=1)
    return top, bottom, (top + bottom) / 2.0


def reversal_signal(market: dict[str, np.ndarray], window: int, touch: float, trend: str, confirm: bool) -> tuple[np.ndarray, np.ndarray]:
    top, bottom, mid = rolling_channel(market, window)
    close = market["close"]
    open_ = market["open"]
    low = market["low"]
    high = market["high"]
    if trend == "relaxed15":
        trend_long = market["15m_relaxed_long"]
        trend_short = market["15m_relaxed_short"]
    elif trend == "strict15":
        trend_long = market["15m_strict_long"]
        trend_short = market["15m_strict_short"]
    else:
        raise ValueError(trend)
    long_touch = np.isfinite(bottom) & (low <= bottom * (1.0 + touch)) & (close < mid) & trend_long
    short_touch = np.isfinite(top) & (high >= top * (1.0 - touch)) & (close > mid) & trend_short
    if confirm:
        long_touch &= close > open_
        short_touch &= close < open_
    signal = np.zeros(len(close), dtype=np.int8)
    signal[long_touch & ~short_touch & market["valid"]] = 1
    signal[short_touch & ~long_touch & market["valid"]] = -1
    # Target is frozen at the midline known at the signal close.
    target = np.where(signal == 1, mid, np.where(signal == -1, mid, np.nan))
    return signal, target


def close_trade(pos: dict[str, Any], market: dict[str, np.ndarray], raw_exit: float, index: int, reason: str) -> dict[str, Any]:
    return base.close_trade(pos, raw_exit, index, reason)


def annotate(trades: list[dict[str, Any]], n: int, name: str) -> list[dict[str, Any]]:
    output = base.add_trade_metadata(trades, EXEC_TF, name)
    for trade in output:
        trade["entry_phase"] = float(trade["entry_index"]) / max(n, 1)
        trade["exit_phase"] = float(trade["exit_index"]) / max(n, 1)
    return output


def simulate(
    symbol: str,
    market: dict[str, np.ndarray],
    signal: np.ndarray,
    target: np.ndarray,
    stop_pct: float,
    min_favorable: float,
    start: int,
    end: int,
    stop_levels: np.ndarray | None = None,
    hold_hours: float = 48.0,
) -> list[dict[str, Any]]:
    n = len(market["close"])
    times = market["times"]
    open_ = market["open"]
    high = market["high"]
    low = market["low"]
    close = market["close"]
    hold_bars = int(round(float(hold_hours) * 60 / base.TF_MINUTES[EXEC_TF]))
    position: dict[str, Any] | None = None
    pending_side = 0
    pending_target = np.nan
    cooldown = start
    trades: list[dict[str, Any]] = []

    def open_position(side: int, raw_price: float, raw_target: float, index: int) -> dict[str, Any] | None:
        exec_entry = base.entry_exec_price(raw_price, side)
        # Require a small positive gross path after entry/exit friction.
        favorable = side * (raw_target / max(exec_entry, 1e-12) - 1.0)
        if not np.isfinite(raw_target) or favorable < min_favorable:
            return None
        pos: dict[str, Any] = {
            "symbol": symbol, "side": side, "signal_index": index - 1,
            "entry_index": index, "entry_time": int(times[index]),
            "initial_raw": raw_price, "times": times, "qty": 0.0,
            "cost_basis": 0.0, "entry_notional": 0.0, "entry_fees": 0.0,
            "fills": [], "add_count": 0, "max_notional": 0.0,
            "max_adverse_pct": 0.0, "cooldown": 0,
            "mid_target_raw": float(raw_target),
            "stop_raw": float(stop_levels[index]) if stop_levels is not None and np.isfinite(stop_levels[index]) else float(raw_price * (1.0 - stop_pct * side)),
        }
        notional = base.INITIAL_NOTIONAL
        qty = notional / max(raw_price, 1e-12)
        fee = base.FEE_SIDE * abs(exec_entry * qty)
        pos["qty"] = qty
        pos["cost_basis"] = exec_entry * qty
        pos["entry_notional"] = abs(exec_entry * qty)
        pos["entry_fees"] = fee
        pos["max_notional"] = pos["entry_notional"]
        pos["fills"] = [{
            "level": 0, "index": index, "time": int(times[index]),
            "raw_price": raw_price, "exec_price": exec_entry, "qty": qty,
            "notional": abs(exec_entry * qty),
            "signal_correct_1h": bool(index + base.horizon_bars(EXEC_TF) < n and side * (close[index + base.horizon_bars(EXEC_TF)] / close[index] - 1.0) > 0),
        }]
        return pos

    for index in range(start, end):
        if position is None and pending_side != 0 and index > cooldown:
            position = open_position(pending_side, float(open_[index]), float(pending_target), index)
            pending_side = 0
            pending_target = np.nan
        if position is not None:
            side = int(position["side"])
            average = float(position["cost_basis"]) / max(float(position["qty"]), 1e-12)
            stop = float(position["stop_raw"])
            target_price = float(position["mid_target_raw"])
            open_price = float(open_[index])
            stop_gap = (side == 1 and open_price <= stop) or (side == -1 and open_price >= stop)
            target_gap = (side == 1 and open_price >= target_price) or (side == -1 and open_price <= target_price)
            stop_hit = stop_gap or ((side == 1 and float(low[index]) <= stop) or (side == -1 and float(high[index]) >= stop))
            target_hit = target_gap or ((side == 1 and float(high[index]) >= target_price) or (side == -1 and float(low[index]) <= target_price))
            position["max_adverse_pct"] = min(float(position["max_adverse_pct"]), side * ((float(low[index]) if side == 1 else float(high[index])) / max(average, 1e-12) - 1.0) * 100.0)
            if stop_hit:
                trades.append(close_trade(position, market, open_price if stop_gap else stop, index, "stop"))
                position = None
                cooldown = index + 1
            elif target_hit:
                trades.append(close_trade(position, market, open_price if target_gap else target_price, index, "mid_target"))
                position = None
                cooldown = index + 1
            elif index - int(position["entry_index"]) >= hold_bars:
                trades.append(close_trade(position, market, float(close[index]), index, "timeout"))
                position = None
                cooldown = index + 1
        if position is None and pending_side == 0 and index >= cooldown and index + 1 < end and int(signal[index]) != 0:
            pending_side = int(signal[index])
            pending_target = float(target[index])
    return trades


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()
    out = args.out if args.out.is_absolute() else (Path.cwd() / args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    symbols = base.common_symbols()
    if 0 < args.limit < len(symbols):
        positions = np.linspace(0, len(symbols) - 1, args.limit, dtype=int)
        symbols = [symbols[int(p)] for p in positions]
    specs = [{"name": f"w{w}_touch{t:.1%}_{trend}_confirm{int(confirm)}_sl{s:.0%}", "window": w, "touch": t, "trend": trend, "confirm": confirm, "stop_pct": s} for w in WINDOWS for t in TOUCHES for trend in TRENDS for confirm in CONFIRM for s in STOPS]
    trades_by = {spec["name"]: [] for spec in specs}
    signals_by = {spec["name"]: 0 for spec in specs}
    dev_end_by_symbol: dict[str, int] = {}
    for count, symbol in enumerate(symbols, start=1):
        market = base.load_market(symbol, EXEC_TF)
        n = len(market["close"])
        dev_end = int(n * DEV)
        dev_end_by_symbol[symbol] = dev_end
        for spec in specs:
            sig, tgt = reversal_signal(market, spec["window"], spec["touch"], spec["trend"], spec["confirm"])
            signals_by[spec["name"]] += int(np.count_nonzero(sig[int(n * 0.20):dev_end]))
            trades_by[spec["name"]].extend(annotate(simulate(symbol, market, sig, tgt, spec["stop_pct"], 0.003, 0, dev_end), n, spec["name"]))
        if count % 10 == 0 or count == len(symbols):
            print(f"top-bottom {count}/{len(symbols)}", flush=True)

    rows = []
    dev_days = len(symbols) * 15.0
    for spec in specs:
        trades = trades_by[spec["name"]]
        f1 = base.summarize_trades(trades, 0.20, 0.375)
        f2 = base.summarize_trades(trades, 0.375, 0.50)
        rate = 100 * signals_by[spec["name"]] / max(dev_days, 1e-12)
        row = {**spec, "mean_win_rate_pct": (f1["win_rate_pct"] + f2["win_rate_pct"]) / 2, "min_win_rate_pct": min(f1["win_rate_pct"], f2["win_rate_pct"]), "mean_net_pnl_usdt": (f1["net_pnl_usdt"] + f2["net_pnl_usdt"]) / 2, "min_net_pnl_usdt": min(f1["net_pnl_usdt"], f2["net_pnl_usdt"]), "max_drawdown_usdt": max(f1["max_drawdown_usdt"], f2["max_drawdown_usdt"]), "mean_trades": (f1["trades"] + f2["trades"]) / 2, "signal_rate_per_100_per_day": rate, "frequency_ok": min(f1["trades"], f2["trades"]) >= 20, "signal_ok": rate >= 50, "accuracy_ok": min(f1["win_rate_pct"], f2["win_rate_pct"]) >= 70, "positive_ok": min(f1["net_pnl_usdt"], f2["net_pnl_usdt"]) > 0}
        row["robust_score"] = row["min_net_pnl_usdt"] - 0.25 * row["max_drawdown_usdt"] + 0.02 * (row["min_win_rate_pct"] - 70)
        rows.append(row)
    table = pd.DataFrame(rows)
    eligible = table[table.frequency_ok & table.signal_ok]
    feasible = eligible[eligible.accuracy_ok & eligible.positive_ok]
    if feasible.empty:
        feasible = eligible[eligible.positive_ok]
    if feasible.empty:
        feasible = eligible if not eligible.empty else table
    selected = feasible.sort_values(["robust_score", "min_net_pnl_usdt", "min_win_rate_pct"], ascending=False, kind="stable").iloc[0]
    table["selected_for_forward"] = table["name"] == selected["name"]
    table.to_csv(out / "development_candidates.csv", index=False)

    chosen = next(spec for spec in specs if spec["name"] == selected["name"])
    forward_trades = []
    signal_count = 0
    signal_correct = 0
    for symbol in symbols:
        market = base.load_market(symbol, EXEC_TF)
        n = len(market["close"])
        start = int(n * DEV)
        sig, tgt = reversal_signal(market, chosen["window"], chosen["touch"], chosen["trend"], chosen["confirm"])
        stats = base.signal_stats(sig, market["close"], start, n, base.horizon_bars(EXEC_TF))
        signal_count += stats["signals"]
        signal_correct += stats["correct"]
        forward_trades.extend(annotate(simulate(symbol, market, sig, tgt, chosen["stop_pct"], 0.003, start, n), n, str(chosen["name"])))
    summary = base.summarize_trades(forward_trades, 0.50, 1.0)
    summary["raw_signal_count"] = signal_count
    summary["raw_signal_accuracy_pct"] = 100 * signal_correct / max(signal_count, 1)
    summary["signal_rate_per_100_per_day"] = 100 * signal_count / max(dev_days, 1e-12)
    report = {"selected": selected.to_dict(), "forward": summary, "target_met": bool(selected.accuracy_ok and selected.positive_ok and summary["win_rate_pct"] >= 70 and summary["net_pnl_usdt"] > 0 and summary["signal_rate_per_100_per_day"] >= 50), "real_orders_allowed": False}
    pd.DataFrame(forward_trades).to_csv(out / "forward_trades.csv", index=False)
    (out / "forward_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "V8_REPORT.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str), flush=True)


if __name__ == "__main__":
    main()
