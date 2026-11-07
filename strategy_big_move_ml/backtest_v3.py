"""v3 回测：v1 状态机 + 入场过滤。

- allow[i] = False 时，第 i 根收盘不发出任何开仓指令（包括反手后的新开仓）；已有持仓的平仓逻辑不受影响，
  反向信号仍会平掉当前持仓。
- streak_k / streak_pause：同一币种连续 streak_k 次止损平仓后，接下来 streak_pause 根 K 线内不开新仓；
  任意一笔非止损平仓会把连续计数清零。
其余与 backtest.run_symbol 完全相同（收盘出信号、下一根开盘成交、止损跳空、冷却、缺口强制平仓、成本）。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

import config_v3 as C
from backtest import COST_SIDE, Trade, _funding_sum


def run_symbol(g, p_long, p_short, p_xl, p_xs, th_entry, th_exit, start, end, funding=None,
               allow=None, streak_k=None, streak_pause=0) -> list[Trade]:
    sym = g["symbol"].iloc[0]
    o = g["open"].to_numpy(); h = g["high"].to_numpy(); l = g["low"].to_numpy()
    c = g["close"].to_numpy(); atr = g["atr24"].to_numpy()
    ot = g["open_time"].to_numpy(); seg = g["segment"].to_numpy(); tm = g["time"].to_numpy()
    ok = g["valid_feat"].to_numpy() & ~np.isnan(p_long)
    in_rng = (g["time"] >= pd.Timestamp(start)).to_numpy() & (g["time"] <= pd.Timestamp(end)).to_numpy()
    n = len(g)
    allow = np.ones(n, bool) if allow is None else np.asarray(allow, bool)
    if funding is not None and C.USE_FUNDING:
        f_times = funding["time"].to_numpy()
        f_cum = np.concatenate([[0.0], np.cumsum(funding["rate"].to_numpy())])
    else:
        f_times = f_cum = None

    trades: list[Trade] = []
    pos = 0; entry_px = stop = 0.0; i_ent = i_sig = 0; cool_until = -1
    pending = None; streak = 0; pause_until = -1

    def close_trade(i_exit_bar, px, t_exit_ms, reason):
        nonlocal pos, streak, pause_until
        gross = pos * (px / entry_px - 1)
        fund = -pos * _funding_sum(f_times, f_cum, int(ot[i_ent]), t_exit_ms) if f_times is not None else 0.0
        cost = 2 * COST_SIDE
        trades.append(Trade(sym, pos, pd.Timestamp(tm[i_sig]), pd.Timestamp(tm[i_ent]), entry_px,
                            pd.Timestamp(t_exit_ms, unit="ms"), px, reason, i_exit_bar - i_ent + 1,
                            gross, cost, fund, gross - cost + fund, i_ent, i_exit_bar))
        pos = 0
        if reason.startswith("stop"):
            streak += 1
            if streak_k is not None and streak >= streak_k:
                pause_until = i_exit_bar + streak_pause
                streak = 0
        else:
            streak = 0

    for i in range(n):
        if pending is not None:
            side, sig = pending; pending = None
            pos = side; entry_px = o[i]; i_ent = i; i_sig = sig
            stop = entry_px - side * C.STOP_ATR_MULT * atr[sig] * c[sig]
        if pos != 0:
            hit = (pos == 1 and l[i] <= stop) or (pos == -1 and h[i] >= stop)
            if hit:
                gapped = (pos == 1 and o[i] <= stop) or (pos == -1 and o[i] >= stop)
                close_trade(i, o[i] if gapped else stop, int(ot[i]) + 1, "stop_gap" if gapped else "stop")
                cool_until = i + C.COOLDOWN_BARS
        last_bar = i == n - 1 or seg[i + 1] != seg[i] or not in_rng[i + 1]
        if pos != 0 and last_bar:
            close_trade(i, c[i], int(ot[i]) + C.BAR_MS, "forced_end")
            cool_until = i + C.COOLDOWN_BARS
            continue
        if last_bar or not in_rng[i] or not ok[i]:
            continue
        can_open = allow[i] and i >= pause_until
        want_long = p_long[i] >= th_entry and p_long[i] > p_short[i]
        want_short = p_short[i] >= th_entry and p_short[i] > p_long[i]
        if pos != 0:
            opposite = want_short if pos == 1 else want_long
            model_exit = (p_xl[i] if pos == 1 else p_xs[i]) >= th_exit
            timeout = i - i_ent + 1 >= C.MAX_HOLD_BARS
            if opposite or model_exit or timeout:
                reason = "reverse" if opposite else ("model_exit" if model_exit else "max_hold")
                side_was = pos
                close_trade(i + 1, o[i + 1], int(ot[i + 1]), reason)
                if opposite and can_open:
                    pending = (-side_was, i)
                else:
                    cool_until = i + 1 + C.COOLDOWN_BARS
        elif i >= cool_until and can_open and (want_long or want_short):
            pending = (1 if want_long else -1, i)
    return trades
