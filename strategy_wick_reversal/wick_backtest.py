"""插针反转回测内核（numba）与统计。

模式 S（信号后市价进场，主方案）
- t 收盘：空仓且过了冷却，score_long[t] ≥ θ（且 ≥ score_short[t]）→ t+1 开盘做多；做空对称；
- 止损 = 入场价 ×(1 − SL)，遇跳空按开盘价；止盈 = 入场价 ×(1 + TP) 限价单（需被穿过 TRADE_THROUGH）；
  同一根同时触及按止损；持仓满 horizon 根 → 下一根开盘平仓；数据缺口或区间结束前按收盘强平。

模式 L（提前挂限价单接针尖，对照）
- t 收盘：在 close×(1 ∓ k·σ) 挂买 / 卖限价单，只对 t+1 有效；最低价穿过买价 TRADE_THROUGH 才算成交
  （开盘已低于买价则按开盘价成交）；同一根两边都成交则放弃；
- 止盈 = 成交价 + r×针深，止损 = 成交价 − s×针深；成交当根若触及止损按止损处理、不允许当根止盈（保守）。

成本：限价成交 MAKER_FEE；市价 TAKER_FEE + 滑点（止损 STOP_SLIPPAGE，其余 MKT_SLIPPAGE）；资金费按结算时刻计。
组合：每币 1/N 资金、1 倍名义、不复利。
"""
from __future__ import annotations

import sys

import numpy as np
import pandas as pd

import wick_config as W

sys.path.insert(0, str(W.FAST_DIR))
from labeling import njit  # noqa: E402

REASONS = ["stop", "stop_gap", "tp", "timeout", "forced_end", "stop_fillbar"]


@njit(cache=True)
def kernel_signal(o, h, l, c, nxt_ok, ok, s_long, s_short, th, tp, sl, horizon, cooldown, through):
    n = len(o); cap = n // 2 + 2
    side_a = np.empty(cap, np.int64); ent_a = np.empty(cap, np.int64); ex_a = np.empty(cap, np.int64)
    epx = np.empty(cap); xpx = np.empty(cap); rs = np.empty(cap, np.int64); m = 0
    pos = 0; entry = 0.0; i_ent = 0; cool = -1; pend = 0
    for i in range(n):
        if pend != 0:
            pos = pend; entry = o[i]; i_ent = i; pend = 0
        if pos != 0:
            stop = entry * (1 - pos * sl); tgt = entry * (1 + pos * tp)
            done = False
            if i > i_ent and ((pos == 1 and o[i] <= stop) or (pos == -1 and o[i] >= stop)):
                xpx[m] = o[i]; rs[m] = 1; done = True
            elif (pos == 1 and l[i] <= stop) or (pos == -1 and h[i] >= stop):
                xpx[m] = stop; rs[m] = 0; done = True
            elif (pos == 1 and h[i] >= tgt * (1 + through)) or (pos == -1 and l[i] <= tgt * (1 - through)):
                xpx[m] = tgt; rs[m] = 2; done = True
            if done:
                side_a[m] = pos; ent_a[m] = i_ent; ex_a[m] = i; epx[m] = entry; m += 1
                pos = 0; cool = i + cooldown
        last = (i == n - 1) or (not nxt_ok[i])
        if pos != 0 and last:
            side_a[m] = pos; ent_a[m] = i_ent; ex_a[m] = i; epx[m] = entry; xpx[m] = c[i]; rs[m] = 4; m += 1
            pos = 0; cool = i + cooldown
            continue
        if last:
            continue
        if pos != 0:
            if i - i_ent + 1 >= horizon:
                side_a[m] = pos; ent_a[m] = i_ent; ex_a[m] = i + 1; epx[m] = entry; xpx[m] = o[i + 1]; rs[m] = 3; m += 1
                pos = 0; cool = i + 1 + cooldown
        elif ok[i] and i >= cool:
            wl = s_long[i] >= th and s_long[i] >= s_short[i]
            ws = s_short[i] >= th and s_short[i] > s_long[i]
            if wl:
                pend = 1
            elif ws:
                pend = -1
    return side_a[:m], ent_a[:m], ex_a[:m], epx[:m], xpx[:m], rs[:m]


@njit(cache=True)
def kernel_limit(o, h, l, c, sig, nxt_ok, ok, k, r, s, horizon, cooldown, through):
    n = len(o); cap = n // 2 + 2
    side_a = np.empty(cap, np.int64); ent_a = np.empty(cap, np.int64); ex_a = np.empty(cap, np.int64)
    epx = np.empty(cap); xpx = np.empty(cap); rs = np.empty(cap, np.int64); m = 0
    pos = 0; entry = 0.0; stop = 0.0; tgt = 0.0; i_ent = 0; cool = -1; both = 0
    for i in range(1, n):
        if pos != 0:
            done = False
            if (pos == 1 and o[i] <= stop) or (pos == -1 and o[i] >= stop):
                xpx[m] = o[i]; rs[m] = 1; done = True
            elif (pos == 1 and l[i] <= stop) or (pos == -1 and h[i] >= stop):
                xpx[m] = stop; rs[m] = 0; done = True
            elif (pos == 1 and h[i] >= tgt * (1 + through)) or (pos == -1 and l[i] <= tgt * (1 - through)):
                xpx[m] = tgt; rs[m] = 2; done = True
            if done:
                side_a[m] = pos; ent_a[m] = i_ent; ex_a[m] = i; epx[m] = entry; m += 1
                pos = 0; cool = i + cooldown
        elif ok[i - 1] and nxt_ok[i - 1] and i - 1 >= cool:
            depth = k * sig[i - 1] * c[i - 1]
            lb = c[i - 1] - depth; ls = c[i - 1] + depth
            fl = l[i] <= lb * (1 - through); fs = h[i] >= ls * (1 + through)
            if fl and fs:
                both += 1
            elif fl or fs:
                pos = 1 if fl else -1
                entry = min(lb, o[i]) if fl else max(ls, o[i])
                stop = entry - pos * s * depth; tgt = entry + pos * r * depth; i_ent = i
                if (pos == 1 and l[i] <= stop) or (pos == -1 and h[i] >= stop):
                    side_a[m] = pos; ent_a[m] = i; ex_a[m] = i; epx[m] = entry; xpx[m] = stop; rs[m] = 5; m += 1
                    pos = 0; cool = i + cooldown
        last = (i == n - 1) or (not nxt_ok[i])
        if pos != 0 and last:
            side_a[m] = pos; ent_a[m] = i_ent; ex_a[m] = i; epx[m] = entry; xpx[m] = c[i]; rs[m] = 4; m += 1
            pos = 0; cool = i + cooldown
        elif pos != 0 and i - i_ent + 1 >= horizon:
            side_a[m] = pos; ent_a[m] = i_ent; ex_a[m] = i + 1; epx[m] = entry; xpx[m] = o[i + 1]; rs[m] = 3; m += 1
            pos = 0; cool = i + 1 + cooldown
    return side_a[:m], ent_a[:m], ex_a[:m], epx[:m], xpx[:m], rs[:m], both


def _frame(bars, side, ient, iex, epx, xpx, rs, entry_cost, fund):
    t = bars["time"].to_numpy(); ot = bars["open_time"].to_numpy()
    exit_cost = np.select([rs == 2, (rs == 0) | (rs == 1) | (rs == 5)],
                          [W.MAKER_FEE, W.TAKER_FEE + W.STOP_SLIPPAGE], W.TAKER_FEE + W.MKT_SLIPPAGE)
    exit_ms = np.where(rs == 3, ot[iex], np.where(rs == 4, ot[iex] + W.BAR_MS, ot[iex] + 1))
    tr = pd.DataFrame({"symbol": bars["symbol"].iloc[0], "side": side, "entry_time": t[ient],
                       "exit_time": pd.to_datetime(exit_ms, unit="ms"), "entry_price": epx, "exit_price": xpx,
                       "reason": [REASONS[r] for r in rs], "bars": iex - ient + 1})
    tr["gross"] = side * (xpx / epx - 1)
    tr["cost"] = entry_cost + exit_cost
    if fund is not None and len(tr):
        ft = fund["time"].to_numpy(); fc = np.concatenate([[0.0], np.cumsum(fund["rate"].to_numpy())])
        tr["funding"] = -side * (fc[np.searchsorted(ft, exit_ms, side="right")] - fc[np.searchsorted(ft, ot[ient], side="right")])
    else:
        tr["funding"] = 0.0
    tr["net"] = tr["gross"] - tr["cost"] + tr["funding"]
    return tr


def _masks(bars, start, end):
    t = bars["time"].to_numpy()
    in_rng = (t >= np.datetime64(pd.Timestamp(start))) & (t <= np.datetime64(pd.Timestamp(end)))
    nxt_ok = np.zeros(len(bars), bool)
    nxt_ok[:-1] = bars["contig"].to_numpy()[1:] & in_rng[1:]
    return in_rng, nxt_ok


def run_signal(bars, s_long, s_short, th, tp, sl, horizon, start, end, fund=None):
    in_rng, nxt_ok = _masks(bars, start, end)
    ok = bars["valid_feat"].to_numpy() & in_rng
    out = kernel_signal(bars["open"].to_numpy(), bars["high"].to_numpy(), bars["low"].to_numpy(),
                        bars["close"].to_numpy(), nxt_ok, ok, s_long, s_short, th, tp, sl, horizon,
                        W.COOLDOWN_BARS, W.TRADE_THROUGH)
    return _frame(bars, *out, W.TAKER_FEE + W.MKT_SLIPPAGE, fund)


def run_limit(bars, k, r, s, horizon, start, end, fund=None):
    in_rng, nxt_ok = _masks(bars, start, end)
    ok = bars["valid_feat"].to_numpy() & in_rng
    *out, both = kernel_limit(bars["open"].to_numpy(), bars["high"].to_numpy(), bars["low"].to_numpy(),
                              bars["close"].to_numpy(), bars["sigma_pct"].to_numpy().astype(np.float64),
                              nxt_ok, ok, k, r, s, horizon, W.COOLDOWN_BARS, W.TRADE_THROUGH)
    return _frame(bars, *out, W.MAKER_FEE, fund)


def summarize(tr: pd.DataFrame, n_sym: int, start: str, end: str, full=False) -> dict:
    if tr is None or len(tr) == 0:
        return {"trades": 0}
    days = (pd.Timestamp(end) - pd.Timestamp(start)).total_seconds() / 86400
    tr = tr.sort_values("exit_time")
    net = tr["net"].to_numpy()
    eq = np.concatenate([[0.0], np.cumsum(net) / n_sym])
    mdd = float(np.max(np.maximum.accumulate(eq) - eq))
    ret = float(net.sum() / n_sym)
    pos_s, neg_s = net[net > 0].sum(), -net[net < 0].sum()
    out = {"trades": int(len(tr)), "trades_per_day": round(len(tr) / days, 2),
           "win_rate": round(float((net > 0).mean()), 4),
           "avg_net_pct": round(float(net.mean() * 100), 4),
           "portfolio_net_return_pct": round(ret * 100, 2), "portfolio_max_drawdown_pct": round(mdd * 100, 2),
           "profit_factor": round(float(pos_s / neg_s), 3) if neg_s > 0 else None}
    if not full:
        return out
    daily = tr.set_index("exit_time").net.resample("1D").sum() / n_sym
    srt = np.sort(net)[::-1]
    side = lambda x: {"trades": int(len(x)), "win_rate": round(float((x.net > 0).mean()), 4),  # noqa: E731
                      "sum_net_pct": round(float(x.net.sum() * 100), 2)} if len(x) else {"trades": 0}
    q = tr.assign(q=tr["exit_time"].dt.to_period("Q").astype(str))
    out.update({
        "avg_win_pct": round(float(net[net > 0].mean() * 100), 3), "avg_loss_pct": round(float(net[net <= 0].mean() * 100), 3),
        "worst_trade_pct": round(float(net.min() * 100), 2), "worst_day_portfolio_pct": round(float(daily.min() * 100), 2),
        "worst_5pct_avg_pct": round(float(np.sort(net)[: max(1, len(net) // 20)].mean() * 100), 2),
        "portfolio_net_excl_top10_pct": round(float((net.sum() - srt[:10].sum()) / n_sym * 100), 2),
        "max_consecutive_losses": int(max(len(x) for x in "".join("L" if v <= 0 else "W" for v in net).split("W"))),
        "median_hold_minutes": float(tr.bars.median()),
        "sum_gross_pct": round(float(tr.gross.sum() * 100), 2), "sum_cost_pct": round(float(tr.cost.sum() * 100), 2),
        "sum_funding_pct": round(float(tr.funding.sum() * 100), 2),
        "long": side(tr[tr.side == 1]), "short": side(tr[tr.side == -1]),
        "by_symbol": {s: side(x) for s, x in tr.groupby("symbol")},
        "exit_reasons": tr.reason.value_counts().to_dict(),
        "by_quarter_net_pct": {k: round(float(x.net.sum() * 100 / n_sym), 2) for k, x in q.groupby("q")},
    })
    return out
