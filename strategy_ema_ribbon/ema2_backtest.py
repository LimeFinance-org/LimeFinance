"""v2 回测内核（1 分钟精度）：市价 / 限价入场、ATR / 结构止损、3:1 止盈、可选保本。

- 市价：信号 K 线收盘后，下一根周期 K 线第一分钟开盘成交（taker + 滑点）；
- 限价：在下一根周期 K 线期间挂单，最低价穿过限价 TP_THROUGH 才成交，成交价 = min(限价, 该分钟开盘)（做空对称），maker 费率；
  成交那一分钟只检查止损（同分钟不允许止盈、不激活保本，偏保守）；周期 K 线结束未成交则撤单；
- 止损：ATR 型 = 成交价 ∓ k×ATR；结构型 = 信号时确定的绝对价位（若成交价使距离 < 1 ATR 则按 1 ATR）；
- 止盈 = 成交价 ± 3 × 止损距离（限价，maker）；每分钟先止损后止盈；
- 保本：之后某分钟最高（最低）价达到 +be×R，从下一分钟起止损移到成交价；
- 持仓满 MAX_HOLD_BARS_V2 根周期 K 线 → 下一分钟开盘市价平仓；1m 缺口或区间结束按收盘平仓；
- 每个币同时一笔；持仓期间的新信号忽略。
"""
from __future__ import annotations

import sys

import numpy as np
import pandas as pd

import ema2_config as C

sys.path.insert(0, str(C.ROOT.parent / "strategy_fast_move_ml"))
from labeling import njit  # noqa: E402

REASONS = ["stop", "stop_gap", "tp", "timeout", "forced_end", "breakeven"]


@njit(cache=True)
def kernel(o, h, l, c, contig, w0, w1, side, lim, dist, stop_abs, min_d, max_hold, end_idx, rr, be, through):
    n = len(w0)
    oe = np.full(n, -1, np.int64); ox = np.full(n, -1, np.int64)
    epx = np.full(n, np.nan); xpx = np.full(n, np.nan); rs = np.full(n, -1, np.int64); dd = np.full(n, np.nan)
    free = -1
    for q in range(n):
        a = w0[q]; b = min(w1[q], end_idx); sd = side[q]
        if a <= free or a > end_idx:
            continue
        j = -1; e = 0.0
        if np.isnan(lim[q]):
            j = a; e = o[a]
        else:
            L = lim[q]
            for k in range(a, b + 1):
                if k > a and not contig[k]:
                    break
                if (sd == 1 and l[k] <= L * (1 - through)) or (sd == -1 and h[k] >= L * (1 + through)):
                    j = k; e = min(L, o[k]) if sd == 1 else max(L, o[k]); break
        if j < 0:
            continue
        if not np.isnan(stop_abs[q]):
            d = max(sd * (e - stop_abs[q]), min_d[q])
        else:
            d = dist[q]
        if not (d > 0):
            continue
        stop = e - sd * d; tgt = e + sd * rr * d; trig = e + sd * be * d
        limit_entry = not np.isnan(lim[q])
        last = min(end_idx, j + max_hold - 1)
        moved = False; done = False; k = j
        while k <= last:
            if k > j and not contig[k]:
                xpx[q] = c[k - 1]; rs[q] = 4; ox[q] = k - 1; done = True; break
            if k > j and ((sd == 1 and o[k] <= stop) or (sd == -1 and o[k] >= stop)):
                xpx[q] = o[k]; rs[q] = 5 if moved else 1; ox[q] = k; done = True; break
            if (sd == 1 and l[k] <= stop) or (sd == -1 and h[k] >= stop):
                xpx[q] = stop; rs[q] = 5 if moved else 0; ox[q] = k; done = True; break
            if not (limit_entry and k == j):
                if (sd == 1 and h[k] >= tgt * (1 + through)) or (sd == -1 and l[k] <= tgt * (1 - through)):
                    xpx[q] = tgt; rs[q] = 2; ox[q] = k; done = True; break
                if be > 0 and not moved and ((sd == 1 and h[k] >= trig) or (sd == -1 and l[k] <= trig)):
                    moved = True; stop = e
            k += 1
        if not done:
            if last == end_idx or last + 1 >= len(o) or not contig[last + 1]:
                xpx[q] = c[last]; rs[q] = 4; ox[q] = last
            else:
                xpx[q] = o[last + 1]; rs[q] = 3; ox[q] = last + 1
        oe[q] = j; epx[q] = e; dd[q] = d; free = ox[q]
    return oe, ox, epx, xpx, rs, dd


def run(sym, m1, bars, side, lim, dist, stop_abs, start, end, tf_minutes, be, fund=None):
    t = bars["time"].to_numpy()
    in_rng = (t >= np.datetime64(pd.Timestamp(start))) & (t <= np.datetime64(pd.Timestamp(end)))
    nxt_ok = np.zeros(len(bars), bool); nxt_ok[:-1] = bars["contig"].to_numpy()[1:] & in_rng[1:]
    has_stop = ~np.isnan(dist) | ~np.isnan(stop_abs)
    idx = np.flatnonzero((side != 0) & in_rng & nxt_ok & has_stop)
    if len(idx) == 0:
        return pd.DataFrame()
    first = bars["m1_first"].to_numpy()
    w0 = first[idx + 1]
    w1 = np.where(idx + 2 < len(bars), first[np.minimum(idx + 2, len(bars) - 1)] - 1, len(m1) - 1)
    ot = m1["open_time"].to_numpy()
    end_idx = int(np.searchsorted(ot, pd.Timestamp(end).value // 1_000_000, side="right") - 1)
    atr = bars["atr"].to_numpy()
    oe, ox, epx, xpx, rs, d = kernel(m1["open"].to_numpy(), m1["high"].to_numpy(), m1["low"].to_numpy(), m1["close"].to_numpy(),
                                     m1["contig"].to_numpy(), w0, w1, side[idx].astype(np.int64), lim[idx], dist[idx],
                                     stop_abs[idx], C.STRUCT_MIN_ATR * atr[idx], C.MAX_HOLD_BARS_V2 * tf_minutes, end_idx,
                                     C.RR, be, C.TP_THROUGH)
    k = oe >= 0
    if not k.any():
        return pd.DataFrame()
    rs = rs[k]; sd = side[idx][k].astype(int)
    tr = pd.DataFrame({"symbol": sym, "side": sd, "sig_bar": idx[k], "entry_time": pd.to_datetime(ot[oe[k]], unit="ms"),
                       "exit_time": pd.to_datetime(ot[ox[k]] + np.where(rs == 3, 0, C.BAR_MS), unit="ms"),
                       "entry_price": epx[k], "exit_price": xpx[k], "dist": d[k], "reason": [REASONS[r] for r in rs],
                       "minutes": ox[k] - oe[k] + 1, "limit_entry": ~np.isnan(lim[idx][k])})
    tr["stop_pct"] = tr.dist / tr.entry_price
    tr["gross"] = tr.side * (tr.exit_price / tr.entry_price - 1)
    entry_cost = np.where(tr.limit_entry, C.MAKER_FEE, C.TAKER_FEE + C.ENTRY_SLIPPAGE)
    exit_cost = np.select([rs == 2, (rs == 0) | (rs == 1) | (rs == 5)], [C.MAKER_FEE, C.TAKER_FEE + C.STOP_SLIPPAGE],
                          C.TAKER_FEE + C.MKT_SLIPPAGE)
    tr["cost"] = entry_cost + exit_cost
    if fund is not None:
        ft = fund["time"].to_numpy(); fc = np.concatenate([[0.0], np.cumsum(fund["rate"].to_numpy())])
        a = np.searchsorted(ft, ot[oe[k]], side="right"); b = np.searchsorted(ft, ot[ox[k]] + C.BAR_MS, side="right")
        tr["funding"] = -tr.side * (fc[b] - fc[a])
    else:
        tr["funding"] = 0.0
    tr["net"] = tr.gross - tr.cost + tr.funding
    tr["R"] = tr.net / tr.stop_pct
    tr["weight"] = np.minimum(C.RISK_PER_TRADE / tr.stop_pct, C.MAX_NOTIONAL)
    tr["pnl"] = tr.weight * tr.net
    return tr


def summarize(tr, start, end, full=False):
    if tr is None or len(tr) == 0:
        return {"trades": 0}
    tr = tr.sort_values("exit_time")
    pnl = tr.pnl.to_numpy(); R = tr.R.to_numpy()
    eq = np.concatenate([[0.0], np.cumsum(pnl)])
    mdd = float(np.max(np.maximum.accumulate(eq) - eq))
    pos_s, neg_s = pnl[pnl > 0].sum(), -pnl[pnl < 0].sum()
    win = R[R > 0]; loss = R[R <= 0]
    out = {"trades": int(len(tr)), "tp_rate": round(float((tr.reason == "tp").mean()), 4),
           "win_rate": round(float((R > 0).mean()), 4),
           "avg_R": round(float(R.mean()), 4), "avg_cost_R": round(float((tr.cost / tr.stop_pct).mean()), 4),
           "realized_payoff": round(float(win.mean() / -loss.mean()), 3) if len(win) and len(loss) and loss.mean() < 0 else None,
           "portfolio_net_return_pct": round(float(pnl.sum() * 100), 2), "portfolio_max_drawdown_pct": round(mdd * 100, 2),
           "profit_factor": round(float(pos_s / neg_s), 3) if neg_s > 0 else None}
    if not full:
        return out
    days = (pd.Timestamp(end) - pd.Timestamp(start)).total_seconds() / 86400
    srt = np.sort(pnl)[::-1]
    side = lambda x: {"trades": int(len(x)), "avg_R": round(float(x.R.mean()), 4), "pnl_pct": round(float(x.pnl.sum() * 100), 2)} if len(x) else {"trades": 0}  # noqa: E731
    q = tr.assign(q=tr.exit_time.dt.to_period("Q").astype(str))
    out.update({"trades_per_month": round(len(tr) / days * 30.44, 1), "avg_win_R": round(float(win.mean()), 3) if len(win) else None,
                "avg_loss_R": round(float(loss.mean()), 3) if len(loss) else None,
                "median_stop_pct": round(float(tr.stop_pct.median() * 100), 3),
                "median_hold_hours": round(float(tr.minutes.median() / 60), 1),
                "max_consecutive_losses": int(max(len(x) for x in "".join("L" if v <= 0 else "W" for v in pnl).split("W"))),
                "portfolio_net_excl_top10_pct": round(float((pnl.sum() - srt[:10].sum()) * 100), 2),
                "long": side(tr[tr.side == 1]), "short": side(tr[tr.side == -1]),
                "by_symbol": {s: side(x) for s, x in tr.groupby("symbol")},
                "R_by_exit": {r: {"n": int(len(x)), "sum_R": round(float(x.R.sum()), 1)} for r, x in tr.groupby("reason")},
                "by_quarter_pnl_pct": {k: round(float(x.pnl.sum() * 100), 2) for k, x in q.groupby("q")}})
    return out
