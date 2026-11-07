"""分钟级因果回测（numba 内核）+ 绩效统计。

执行规则（同 strategy_big_move_ml v1，并满足 AI_RESEARCH_HANDOFF.md 的强制检查）
- 第 t 根 1m K 线收盘后得到概率，最早在 t+1 开盘成交；
- 空仓：P(多) ≥ θ_entry 且 P(多) > P(空) → 下一根开盘开多；空单对称；平仓后冷却 COOLDOWN_BARS；
- 持仓：初始止损 = 入场价 ∓ stop_sigma·σ(信号 K 线)·价格；每根先查止损（开盘越过按开盘价，否则按止损价）；
  收盘时 P(平) ≥ θ_exit、反向信号（反手）或持仓满 MAX_HOLD_BARS → 下一根开盘平仓；
- 任何数据缺口（下一根不连续）或区间结束前，按该根收盘强制平仓；
- 成本：每边手续费 + 滑点；资金费按结算时刻计入；每币 1/N 资金、1 倍名义、不复利。
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

import config as C
from labeling import njit

REASONS = ["stop", "stop_gap", "forced_end", "reverse", "model_exit", "max_hold"]


@njit(cache=True)
def _kernel(o, h, l, c, sig, nxt_ok, ok, p_long, p_short, p_xl, p_xs,
            th_e, th_x, stop_k, max_hold, cooldown):
    n = len(o)
    cap = n // 2 + 1
    side_a = np.empty(cap, np.int64); sig_a = np.empty(cap, np.int64); ent_a = np.empty(cap, np.int64)
    ex_a = np.empty(cap, np.int64); epx_a = np.empty(cap, np.float64); xpx_a = np.empty(cap, np.float64)
    rs_a = np.empty(cap, np.int64)
    m = 0
    pos = 0; entry = 0.0; stop = 0.0; i_ent = 0; i_sig = 0; cool = -1
    pend_side = 0; pend_sig = 0
    for i in range(n):
        if pend_side != 0:
            pos = pend_side; entry = o[i]; i_ent = i; i_sig = pend_sig
            stop = entry - pos * stop_k * sig[pend_sig] * c[pend_sig]
            pend_side = 0
        if pos != 0:
            hit = (pos == 1 and l[i] <= stop) or (pos == -1 and h[i] >= stop)
            if hit:
                gap = (pos == 1 and o[i] <= stop) or (pos == -1 and o[i] >= stop)
                side_a[m] = pos; sig_a[m] = i_sig; ent_a[m] = i_ent; ex_a[m] = i
                epx_a[m] = entry; xpx_a[m] = o[i] if gap else stop; rs_a[m] = 1 if gap else 0; m += 1
                pos = 0; cool = i + cooldown
        last = (i == n - 1) or (not nxt_ok[i])
        if pos != 0 and last:
            side_a[m] = pos; sig_a[m] = i_sig; ent_a[m] = i_ent; ex_a[m] = i
            epx_a[m] = entry; xpx_a[m] = c[i]; rs_a[m] = 2; m += 1
            pos = 0; cool = i + cooldown
            continue
        if last or not ok[i]:
            continue
        wl = p_long[i] >= th_e and p_long[i] > p_short[i]
        ws = p_short[i] >= th_e and p_short[i] > p_long[i]
        if pos != 0:
            opp = ws if pos == 1 else wl
            mx = (p_xl[i] if pos == 1 else p_xs[i]) >= th_x
            to = i - i_ent + 1 >= max_hold
            if opp or mx or to:
                side_a[m] = pos; sig_a[m] = i_sig; ent_a[m] = i_ent; ex_a[m] = i + 1
                epx_a[m] = entry; xpx_a[m] = o[i + 1]
                rs_a[m] = 3 if opp else (4 if mx else 5); m += 1
                if opp:
                    pend_side = -pos; pend_sig = i
                else:
                    cool = i + 1 + cooldown
                pos = 0
        elif i >= cool and (wl or ws):
            pend_side = 1 if wl else -1; pend_sig = i
    return side_a[:m], sig_a[:m], ent_a[:m], ex_a[:m], epx_a[:m], xpx_a[:m], rs_a[:m]


def run_symbol(g: pd.DataFrame, pr: pd.DataFrame, th_e: float, th_x: float, stop_k: float,
               start: str, end: str, funding: pd.DataFrame | None, slippage: float | None = None) -> pd.DataFrame:
    """g、pr 按时间排序、索引从 0 连续。返回逐笔交易表。"""
    t = g["time"].to_numpy()
    in_rng = (t >= np.datetime64(pd.Timestamp(start))) & (t <= np.datetime64(pd.Timestamp(end)))
    contig = g["contig"].to_numpy()
    nxt_ok = np.zeros(len(g), bool)
    nxt_ok[:-1] = contig[1:] & in_rng[1:]
    ok = g["valid_feat"].to_numpy() & in_rng & ~np.isnan(pr["p_long"].to_numpy())
    side, isig, ient, iex, epx, xpx, rs = _kernel(
        g["open"].to_numpy(), g["high"].to_numpy(), g["low"].to_numpy(), g["close"].to_numpy(),
        g["sigma"].to_numpy().astype(np.float64), nxt_ok, ok,
        pr["p_long"].to_numpy(), pr["p_short"].to_numpy(), pr["p_exit_long"].to_numpy(),
        pr["p_exit_short"].to_numpy(), th_e, th_x, stop_k, C.MAX_HOLD_BARS, C.COOLDOWN_BARS)
    ot = g["open_time"].to_numpy()
    cost_side = C.FEE_PER_SIDE + (C.SLIPPAGE_PER_SIDE if slippage is None else slippage)
    tr = pd.DataFrame({
        "symbol": g["symbol"].iloc[0], "side": side, "i_sig": isig, "i_entry": ient, "i_exit": iex,
        "signal_time": t[isig], "entry_time": t[ient], "entry_price": epx, "exit_price": xpx,
        "reason": [REASONS[r] for r in rs],
    })
    # 平仓时刻：止损在该根 K 线内（含该根开盘结算），其余在 i_exit 开盘 / 收盘
    exit_ms = np.where(rs <= 1, ot[iex] + 1, np.where(rs == 2, ot[iex] + C.BAR_MS, ot[iex]))
    tr["exit_time"] = pd.to_datetime(exit_ms, unit="ms")
    tr["bars"] = iex - ient + 1
    tr["gross"] = side * (xpx / epx - 1)
    tr["cost"] = 2 * cost_side
    if funding is not None and C.USE_FUNDING and len(tr):
        ft = funding["time"].to_numpy(); fc = np.concatenate([[0.0], np.cumsum(funding["rate"].to_numpy())])
        a = np.searchsorted(ft, ot[ient], side="right"); b = np.searchsorted(ft, exit_ms, side="right")
        tr["funding"] = -side * (fc[b] - fc[a])
    else:
        tr["funding"] = 0.0
    tr["net"] = tr["gross"] - tr["cost"] + tr["funding"]
    return tr


# ------------------------------------------------------------------ 统计
def wilson(k: int, n: int, z: float = 1.96):
    if n == 0:
        return (float("nan"), float("nan"))
    p = k / n; d = 1 + z * z / n; m = (p + z * z / (2 * n)) / d
    w = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (m - w, m + w)


def equity_curve(trades: pd.DataFrame, bars: dict, n_sym: int) -> pd.Series:
    """逐分钟盯市组合权益（占初始资金，不复利）。"""
    series = []
    for sym, tr in trades.groupby("symbol"):
        g = bars[sym]
        cl = g["close"].to_numpy()
        inc = np.zeros(len(g))
        cost_half = tr["cost"].to_numpy() / 2
        for k, (ie, ix, sd, ep, nt) in enumerate(zip(tr.i_entry, tr.i_exit, tr.side, tr.entry_price, tr.net)):
            path = sd * (cl[ie:ix + 1] / ep - 1) - cost_half[k]
            path[-1] = nt
            inc[ie:ix + 1] += np.diff(np.concatenate([[0.0], path]))
        nz = inc != 0
        series.append(pd.Series(inc[nz] / n_sym, index=g["time"].to_numpy()[nz]))
    if not series:
        return pd.Series(dtype=float)
    s = pd.concat(series)
    return s.groupby(level=0).sum().sort_index().cumsum()


def max_drawdown(eq: pd.Series) -> float:
    if eq.empty:
        return 0.0
    e = np.concatenate([[0.0], eq.to_numpy()])
    return float(np.max(np.maximum.accumulate(e) - e))


def summarize(tr: pd.DataFrame, bars: dict, n_sym: int, start: str, end: str, full: bool = True) -> dict:
    if tr is None or len(tr) == 0:
        return {"trades": 0}
    days = (pd.Timestamp(end) - pd.Timestamp(start)).total_seconds() / 86400
    net = tr["net"].to_numpy()
    wins = int((net > 0).sum())
    eq = equity_curve(tr, bars, n_sym)
    mdd = max_drawdown(eq)
    ret = float(net.sum() / n_sym)
    pos_s, neg_s = net[net > 0].sum(), -net[net < 0].sum()
    out = {
        "trades": int(len(tr)), "trades_per_day": round(len(tr) / days, 2),
        "win_rate": round(wins / len(tr), 4),
        "portfolio_net_return_pct": round(ret * 100, 2),
        "portfolio_max_drawdown_pct": round(mdd * 100, 2),
        "return_over_maxdd": round(ret / mdd, 3) if mdd > 0 else None,
        "profit_factor": round(float(pos_s / neg_s), 3) if neg_s > 0 else None,
        "avg_net_per_trade_pct": round(float(net.mean() * 100), 4),
    }
    if not full:
        return out
    srt = np.sort(net)[::-1]
    df = tr.assign(q=tr["exit_time"].dt.to_period("Q").astype(str))
    side = lambda x: {"trades": int(len(x)), "win_rate": round(float((x.net > 0).mean()), 4),  # noqa: E731
                      "sum_net_pct": round(float(x.net.sum() * 100), 2)} if len(x) else {"trades": 0}
    out.update({
        "win_rate_95ci": [round(x, 4) for x in wilson(wins, len(tr))],
        "avg_win_pct": round(float(net[net > 0].mean() * 100), 3) if wins else None,
        "avg_loss_pct": round(float(net[net <= 0].mean() * 100), 3) if wins < len(net) else None,
        "sum_gross_pct": round(float(tr.gross.sum() * 100), 2),
        "sum_cost_pct": round(float(tr.cost.sum() * 100), 2),
        "sum_funding_pct": round(float(tr.funding.sum() * 100), 2),
        "worst_trade_pct": round(float(net.min() * 100), 2),
        "best_trade_pct": round(float(net.max() * 100), 2),
        "worst_5pct_avg_pct": round(float(np.sort(net)[: max(1, len(net) // 20)].mean() * 100), 2),
        "top10_share": round(float(srt[:10].sum() / net.sum()), 3) if net.sum() > 0 else None,
        "portfolio_net_excl_top10_pct": round(float((net.sum() - srt[:10].sum()) / n_sym * 100), 2),
        "max_consecutive_losses": int(max(len(s) for s in "".join(
            "L" if x <= 0 else "W" for x in tr.sort_values("exit_time").net).split("W"))),
        "avg_hold_minutes": round(float(tr.bars.mean()), 1),
        "median_hold_minutes": float(tr.bars.median()),
        "long": side(df[df.side == 1]), "short": side(df[df.side == -1]),
        "by_symbol": {s: side(x) for s, x in df.groupby("symbol")},
        "exit_reasons": df.reason.value_counts().to_dict(),
        "by_quarter_net_pct": {q: round(float(x.net.sum() * 100 / n_sym), 2) for q, x in df.groupby("q")},
    })
    return out
