"""因果回测状态机 + 绩效统计。

执行规则（与 AI_RESEARCH_HANDOFF.md 的强制检查一致）
- 第 t 根 K 线收盘后用 t 及之前的特征得到概率；信号最早在 t+1 开盘成交。
- 空仓：P(多) ≥ θ_entry 且 P(多) > P(空) → t+1 开盘开多；空单对称。平仓后冷却 COOLDOWN_BARS 根。
- 持仓：
  * 止损 = 入场价 ∓ STOP_ATR_MULT × ATR(信号 K 线)。每根 K 线先检查止损：
    开盘已越过止损按开盘价成交（跳空），否则盘中触及按止损价成交。止损在入场那根 K 线就生效。
  * 该 K 线收盘时，若 P(平多) ≥ θ_exit、或出现反向开仓信号、或持仓达到 MAX_HOLD_BARS，
    在下一根开盘平仓；若是反向信号则同一开盘价反手开仓。
  * 数据缺口前最后一根、或回测区间结束时，按该根收盘价强制平仓。
- 成本：每边 FEE_PER_SIDE + SLIPPAGE_PER_SIDE；资金费按持仓期间经过的结算时刻累计
  （多头支付正费率，空头收取），名义金额近似为入场名义。
- 组合：每个币种分配 1/N 资金，1 倍名义、不复利；按每根 K 线收盘逐笔盯市计算权益与回撤。
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import pandas as pd

import config as C

COST_SIDE = C.FEE_PER_SIDE + C.SLIPPAGE_PER_SIDE


@dataclass
class Trade:
    symbol: str
    side: int            # +1 多, -1 空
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
    net: float
    i_entry: int
    i_exit: int          # 平仓所在 K 线索引（盯市用）


def _funding_sum(f_times: np.ndarray, f_cum: np.ndarray, t0: int, t1: int) -> float:
    """结算时刻 ∈ (t0, t1] 的资金费率之和。"""
    if f_times is None or len(f_times) == 0:
        return 0.0
    a = np.searchsorted(f_times, t0, side="right")
    b = np.searchsorted(f_times, t1, side="right")
    return float(f_cum[b] - f_cum[a])


def run_symbol(
    g: pd.DataFrame,
    p_long: np.ndarray, p_short: np.ndarray, p_xl: np.ndarray, p_xs: np.ndarray,
    th_entry: float, th_exit: float, start: str, end: str,
    funding: pd.DataFrame | None = None,
) -> list[Trade]:
    """单币种回测。g 必须按时间排序且索引从 0 连续。"""
    sym = g["symbol"].iloc[0]
    o = g["open"].to_numpy(); h = g["high"].to_numpy(); l = g["low"].to_numpy()
    c = g["close"].to_numpy(); atr = g["atr24"].to_numpy()
    ot = g["open_time"].to_numpy(); seg = g["segment"].to_numpy()
    tm = g["time"].to_numpy()
    ok = g["valid_feat"].to_numpy() & ~np.isnan(p_long)
    in_rng = (g["time"] >= pd.Timestamp(start)).to_numpy() & (g["time"] <= pd.Timestamp(end)).to_numpy()
    n = len(g)
    if funding is not None and C.USE_FUNDING:
        f_times = funding["time"].to_numpy()
        f_cum = np.concatenate([[0.0], np.cumsum(funding["rate"].to_numpy())])
    else:
        f_times, f_cum = None, None

    trades: list[Trade] = []
    pos = 0; entry_px = stop = 0.0; i_ent = i_sig = 0; cool_until = -1
    pending: tuple[int, int] | None = None   # (side, signal_index) 下一根开盘执行的开仓

    def close_trade(i_exit_bar: int, px: float, t_exit_ms: int, reason: str) -> None:
        nonlocal pos
        gross = pos * (px / entry_px - 1)
        fund = -pos * _funding_sum(f_times, f_cum, int(ot[i_ent]), t_exit_ms) if f_times is not None else 0.0
        cost = 2 * COST_SIDE
        trades.append(Trade(
            sym, pos, pd.Timestamp(tm[i_sig]), pd.Timestamp(tm[i_ent]), entry_px,
            pd.Timestamp(t_exit_ms, unit="ms"), px, reason, i_exit_bar - i_ent + 1,
            gross, cost, fund, gross - cost + fund, i_ent, i_exit_bar,
        ))
        pos = 0

    for i in range(n):
        # ---- 1) 本根开盘：执行上一根收盘发出的指令
        if pending is not None:
            side, sig = pending; pending = None
            pos = side; entry_px = o[i]; i_ent = i; i_sig = sig
            stop = entry_px - side * C.STOP_ATR_MULT * atr[sig] * c[sig]
        # ---- 2) 盘中止损
        if pos != 0:
            hit = (pos == 1 and l[i] <= stop) or (pos == -1 and h[i] >= stop)
            if hit:
                gapped = (pos == 1 and o[i] <= stop) or (pos == -1 and o[i] >= stop)
                close_trade(i, o[i] if gapped else stop, int(ot[i]) + 1, "stop_gap" if gapped else "stop")
                cool_until = i + C.COOLDOWN_BARS
        # ---- 3) 收盘：段尾/区间尾强制平仓
        last_bar = i == n - 1 or seg[i + 1] != seg[i] or not in_rng[i + 1]
        if pos != 0 and last_bar:
            close_trade(i, c[i], int(ot[i]) + C.BAR_MS, "forced_end")
            cool_until = i + C.COOLDOWN_BARS
            continue
        if last_bar or not in_rng[i] or not ok[i]:
            continue
        # ---- 4) 收盘：根据概率决定下一根开盘的动作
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


# ------------------------------------------------------------------ 统计
def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (float("nan"), float("nan"))
    p = k / n
    d = 1 + z * z / n
    m = (p + z * z / (2 * n)) / d
    w = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (m - w, m + w)


def equity_curve(trades: list[Trade], bars: dict[str, pd.DataFrame], n_sym: int) -> pd.Series:
    """每根 K 线收盘的组合盯市权益（收益率累计，1/N 资金分配，不复利）。"""
    incs: dict[pd.Timestamp, float] = {}
    for tr in trades:
        g = bars[tr.symbol]
        closes = g["close"].to_numpy()[tr.i_entry:tr.i_exit + 1]
        times = g["time"].to_numpy()[tr.i_entry:tr.i_exit + 1]
        path = tr.side * (closes / tr.entry_price - 1) - COST_SIDE
        path[-1] = tr.net
        inc = np.diff(np.concatenate([[0.0], path]))
        for t, v in zip(times, inc):
            incs[t] = incs.get(t, 0.0) + v / n_sym
    if not incs:
        return pd.Series(dtype=float)
    s = pd.Series(incs).sort_index()
    return s.cumsum()


def max_drawdown(eq: pd.Series) -> float:
    if eq.empty:
        return 0.0
    e = np.concatenate([[0.0], eq.to_numpy()])
    return float(np.max(np.maximum.accumulate(e) - e))


def summarize(trades: list[Trade], bars: dict[str, pd.DataFrame], n_sym: int,
              start: str, end: str) -> dict:
    months = (pd.Timestamp(end) - pd.Timestamp(start)).days / 30.44
    if not trades:
        return {"trades": 0}
    net = np.array([t.net for t in trades]); gross = np.array([t.gross for t in trades])
    wins = int((net > 0).sum())
    eq = equity_curve(trades, bars, n_sym)
    mdd = max_drawdown(eq)
    port_ret = float(net.sum() / n_sym)
    pos_sum = net[net > 0].sum(); neg_sum = -net[net < 0].sum()
    df = pd.DataFrame([t.__dict__ for t in trades])
    df["q"] = df["exit_time"].dt.to_period("Q").astype(str)
    out = {
        "trades": len(trades),
        "trades_per_month": round(len(trades) / months, 2),
        "win_rate": round(wins / len(trades), 4),
        "win_rate_95ci": [round(x, 4) for x in wilson(wins, len(trades))],
        "avg_net_per_trade_pct": round(float(net.mean() * 100), 3),
        "median_net_per_trade_pct": round(float(np.median(net) * 100), 3),
        "avg_win_pct": round(float(net[net > 0].mean() * 100), 3) if wins else None,
        "avg_loss_pct": round(float(net[net <= 0].mean() * 100), 3) if wins < len(net) else None,
        "profit_factor": round(float(pos_sum / neg_sum), 3) if neg_sum > 0 else None,
        "sum_gross_pct": round(float(gross.sum() * 100), 2),
        "sum_cost_pct": round(float(df.cost.sum() * 100), 2),
        "sum_funding_pct": round(float(df.funding.sum() * 100), 2),
        "sum_net_pct": round(float(net.sum() * 100), 2),
        "portfolio_net_return_pct": round(port_ret * 100, 2),
        "portfolio_max_drawdown_pct": round(mdd * 100, 2),
        "return_over_maxdd": round(port_ret / mdd, 3) if mdd > 0 else None,
        "worst_trade_pct": round(float(net.min() * 100), 2),
        "best_trade_pct": round(float(net.max() * 100), 2),
        "worst_5pct_avg_pct": round(float(np.sort(net)[: max(1, len(net) // 20)].mean() * 100), 2),
        "avg_hold_hours": round(float(df.bars.mean()), 1),
        "long": _side_stats(df[df.side == 1]),
        "short": _side_stats(df[df.side == -1]),
        "by_symbol": {s: _side_stats(x) for s, x in df.groupby("symbol")},
        "exit_reasons": df.reason.value_counts().to_dict(),
        "by_quarter_net_pct": {q: round(float(x.net.sum() * 100 / n_sym), 2) for q, x in df.groupby("q")},
    }
    return out


def _side_stats(df: pd.DataFrame) -> dict:
    if df.empty:
        return {"trades": 0}
    return {
        "trades": int(len(df)),
        "win_rate": round(float((df.net > 0).mean()), 4),
        "sum_net_pct": round(float(df.net.sum() * 100), 2),
        "avg_net_pct": round(float(df.net.mean() * 100), 3),
    }
