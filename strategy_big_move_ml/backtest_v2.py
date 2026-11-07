"""v2 回测：v1 状态机 + 移动止损 + 按风险定额仓位。

与 v1 相同：收盘出信号、下一根开盘成交、止损跳空按开盘价、反手、冷却、缺口前强制平仓、
手续费 + 滑点 + 资金费。

新增
- weight：该笔名义占总资金的比例。sizing="risk" 时 = RISK_PER_TRADE / 初始止损距离（上限 MAX_POS_WEIGHT）；
  sizing="risk_capped" 时 = min(RISK_PER_TRADE / 初始止损距离, 1/币种数)；sizing="fixed" 时 = 1/币种数（即 v1）。组合收益 = Σ weight × 单笔收益率（不复利）。
- 移动止损：在第 i 根收盘后用该根最高/最低价更新最有利价格，满足激活条件后上移止损，
  从第 i+1 根开始生效（不在同一根 K 线内假设先后顺序，偏保守）。
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

import config_v2 as C
from backtest import COST_SIDE, _funding_sum, max_drawdown, wilson


@dataclass
class TradeV2:
    symbol: str
    side: int
    signal_time: pd.Timestamp
    entry_time: pd.Timestamp
    entry_price: float
    exit_time: pd.Timestamp
    exit_price: float
    reason: str
    bars: int
    gross: float
    cost: float
    funding: float
    net: float          # 单笔收益率（相对名义）
    weight: float       # 名义 / 总资金
    pnl: float          # weight × net，占总资金
    i_entry: int
    i_exit: int


def run_symbol(g, p_long, p_short, p_xl, p_xs, th_entry, th_exit, start, end, funding=None,
               trail=None, act=2.0, sizing="risk", n_sym=4) -> list[TradeV2]:
    sym = g["symbol"].iloc[0]
    o = g["open"].to_numpy(); h = g["high"].to_numpy(); l = g["low"].to_numpy()
    c = g["close"].to_numpy(); atr = g["atr24"].to_numpy()
    ot = g["open_time"].to_numpy(); seg = g["segment"].to_numpy(); tm = g["time"].to_numpy()
    ok = g["valid_feat"].to_numpy() & ~np.isnan(p_long)
    in_rng = (g["time"] >= pd.Timestamp(start)).to_numpy() & (g["time"] <= pd.Timestamp(end)).to_numpy()
    n = len(g)
    if funding is not None and C.USE_FUNDING:
        f_times = funding["time"].to_numpy()
        f_cum = np.concatenate([[0.0], np.cumsum(funding["rate"].to_numpy())])
    else:
        f_times = f_cum = None

    trades: list[TradeV2] = []
    pos = 0; entry_px = stop = best = atr_px = w = 0.0; i_ent = i_sig = 0; cool_until = -1
    pending = None

    def close_trade(i_exit_bar, px, t_exit_ms, reason):
        nonlocal pos
        gross = pos * (px / entry_px - 1)
        fund = -pos * _funding_sum(f_times, f_cum, int(ot[i_ent]), t_exit_ms) if f_times is not None else 0.0
        cost = 2 * COST_SIDE
        net = gross - cost + fund
        trades.append(TradeV2(sym, pos, pd.Timestamp(tm[i_sig]), pd.Timestamp(tm[i_ent]), entry_px,
                              pd.Timestamp(t_exit_ms, unit="ms"), px, reason, i_exit_bar - i_ent + 1,
                              gross, cost, fund, net, w, w * net, i_ent, i_exit_bar))
        pos = 0

    for i in range(n):
        if pending is not None:
            side, sig = pending; pending = None
            pos = side; entry_px = o[i]; i_ent = i; i_sig = sig
            atr_px = atr[sig] * c[sig]
            stop = entry_px - side * C.STOP_ATR_MULT * atr_px
            best = entry_px
            dist = abs(entry_px - stop) / entry_px
            if sizing == "risk":
                w = min(C.RISK_PER_TRADE / dist, C.MAX_POS_WEIGHT)
            elif sizing == "risk_capped":
                w = min(C.RISK_PER_TRADE / dist, 1.0 / n_sym)
            else:
                w = 1.0 / n_sym
        if pos != 0:
            hit = (pos == 1 and l[i] <= stop) or (pos == -1 and h[i] >= stop)
            if hit:
                gapped = (pos == 1 and o[i] <= stop) or (pos == -1 and o[i] >= stop)
                trailed = (pos == 1 and stop > entry_px - C.STOP_ATR_MULT * atr_px + 1e-12) or \
                          (pos == -1 and stop < entry_px + C.STOP_ATR_MULT * atr_px - 1e-12)
                tag = "trail" if trailed else "stop"
                close_trade(i, o[i] if gapped else stop, int(ot[i]) + 1, tag + ("_gap" if gapped else ""))
                cool_until = i + C.COOLDOWN_BARS
        last_bar = i == n - 1 or seg[i + 1] != seg[i] or not in_rng[i + 1]
        if pos != 0 and last_bar:
            close_trade(i, c[i], int(ot[i]) + C.BAR_MS, "forced_end")
            cool_until = i + C.COOLDOWN_BARS
            continue
        # 收盘后更新移动止损（下一根生效）
        if pos != 0 and trail is not None:
            best = max(best, h[i]) if pos == 1 else min(best, l[i])
            if pos * (best - entry_px) >= act * atr_px:
                new = best - pos * trail * atr_px
                stop = max(stop, new) if pos == 1 else min(stop, new)
        if last_bar or not in_rng[i] or not ok[i]:
            continue
        want_long = p_long[i] >= th_entry and p_long[i] > p_short[i]
        want_short = p_short[i] >= th_entry and p_short[i] > p_long[i]
        if pos != 0:
            opposite = want_short if pos == 1 else want_long
            model_exit = (p_xl[i] if pos == 1 else p_xs[i]) >= th_exit
            timeout = i - i_ent + 1 >= C.MAX_HOLD_BARS
            if opposite or model_exit or timeout:
                reason = "reverse" if opposite else ("model_exit" if model_exit else "max_hold")
                close_trade(i + 1, o[i + 1], int(ot[i + 1]), reason)
                if opposite:
                    pending = (-trades[-1].side, i)
                else:
                    cool_until = i + 1 + C.COOLDOWN_BARS
        elif i >= cool_until and (want_long or want_short):
            pending = (1 if want_long else -1, i)
    return trades


def equity_curve(trades, bars) -> tuple[pd.Series, pd.Series]:
    """逐 K 线盯市权益（占总资金）与总名义敞口。"""
    incs: dict = {}; expo: dict = {}
    for tr in trades:
        g = bars[tr.symbol]
        closes = g["close"].to_numpy()[tr.i_entry:tr.i_exit + 1]
        times = g["time"].to_numpy()[tr.i_entry:tr.i_exit + 1]
        path = tr.side * (closes / tr.entry_price - 1) - COST_SIDE
        path[-1] = tr.net
        inc = np.diff(np.concatenate([[0.0], path])) * tr.weight
        for t, v in zip(times, inc):
            incs[t] = incs.get(t, 0.0) + v
            expo[t] = expo.get(t, 0.0) + tr.weight
    if not incs:
        return pd.Series(dtype=float), pd.Series(dtype=float)
    return pd.Series(incs).sort_index().cumsum(), pd.Series(expo).sort_index()


def summarize(trades, bars, start, end) -> dict:
    if not trades:
        return {"trades": 0}
    months = (pd.Timestamp(end) - pd.Timestamp(start)).days / 30.44
    df = pd.DataFrame([t.__dict__ for t in trades])
    net, pnl = df.net.to_numpy(), df.pnl.to_numpy()
    wins = int((net > 0).sum())
    eq, ex = equity_curve(trades, bars)
    mdd = max_drawdown(eq)
    ret = float(pnl.sum())
    pos_sum, neg_sum = pnl[pnl > 0].sum(), -pnl[pnl < 0].sum()
    srt = np.sort(pnl)[::-1]
    df["q"] = df["exit_time"].dt.to_period("Q").astype(str)
    side = lambda x: {"trades": int(len(x)), "win_rate": round(float((x.net > 0).mean()), 4),  # noqa: E731
                      "pnl_pct": round(float(x.pnl.sum() * 100), 2)} if len(x) else {"trades": 0}
    return {
        "trades": len(df), "trades_per_month": round(len(df) / months, 2),
        "win_rate": round(wins / len(df), 4),
        "win_rate_95ci": [round(x, 4) for x in wilson(wins, len(df))],
        "portfolio_net_return_pct": round(ret * 100, 2),
        "portfolio_max_drawdown_pct": round(mdd * 100, 2),
        "return_over_maxdd": round(ret / mdd, 3) if mdd > 0 else None,
        "profit_factor": round(float(pos_sum / neg_sum), 3) if neg_sum > 0 else None,
        "avg_pnl_per_trade_pct": round(float(pnl.mean() * 100), 3),
        "worst_trade_pnl_pct": round(float(pnl.min() * 100), 2),
        "best_trade_pnl_pct": round(float(pnl.max() * 100), 2),
        "worst_5pct_avg_pnl_pct": round(float(np.sort(pnl)[: max(1, len(pnl) // 20)].mean() * 100), 2),
        "top5_share": round(float(srt[:5].sum() / pnl.sum()), 3) if pnl.sum() > 0 else None,
        "net_excl_top10_pct": round(float((pnl.sum() - srt[:10].sum()) * 100), 2),
        "max_consecutive_losses": int(max(len(s) for s in "".join(
            "L" if x <= 0 else "W" for x in df.sort_values("exit_time").net).split("W"))),
        "avg_weight": round(float(df.weight.mean()), 3),
        "max_gross_exposure": round(float(ex.max()), 3) if len(ex) else 0.0,
        "avg_hold_hours": round(float(df.bars.mean()), 1),
        "sum_cost_pnl_pct": round(float((df.cost * df.weight).sum() * 100), 2),
        "sum_funding_pnl_pct": round(float((df.funding * df.weight).sum() * 100), 2),
        "long": side(df[df.side == 1]), "short": side(df[df.side == -1]),
        "by_symbol": {s: side(x) for s, x in df.groupby("symbol")},
        "exit_reasons": df.reason.value_counts().to_dict(),
        "by_quarter_pnl_pct": {q: round(float(x.pnl.sum() * 100), 2) for q, x in df.groupby("q")},
    }
