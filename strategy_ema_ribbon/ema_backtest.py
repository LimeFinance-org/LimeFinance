"""回测：周期 K 线收盘出信号 → 下一根周期 K 线开盘（对应 1m 开盘）市价进场 → 在 1m 数据上逐分钟判断止损 / 止盈。

- 止损 = 进场价 ∓ 距离（距离在信号 K 线收盘时确定）；止盈 = 进场价 ± 3 × 距离（限价，需穿过 TP_THROUGH）；
- 每分钟先查止损（开盘已越过按开盘价），再查止盈；同一分钟同时触及按止损；
- 持仓满 MAX_HOLD_BARS 根周期 K 线 → 下一分钟开盘市价平仓；遇 1m 数据缺口或区间结束 → 按缺口前 / 最后一分钟收盘平仓；
- 每个币同一时间最多一笔；持仓期间出现的新信号忽略；
- 成本：进场 taker + 滑点；止损 taker + STOP_SLIPPAGE；止盈 maker；超时 / 强平 taker + MKT_SLIPPAGE；资金费按结算时刻计；
- 仓位：每笔亏到止损 = 总资金 RISK_PER_TRADE，名义上限 MAX_NOTIONAL；组合收益 = Σ 名义 × 单笔收益率（不复利）。
"""
from __future__ import annotations

import sys

import numpy as np
import pandas as pd

import ema_config as E

sys.path.insert(0, str(E.ROOT.parent / "strategy_fast_move_ml"))
from labeling import njit  # noqa: E402

REASONS = ["stop", "stop_gap", "tp", "timeout", "forced_end"]


@njit(cache=True)
def kernel(o, h, l, c, contig, ent, side, dist, max_hold, end_idx, rr, through):
    n = len(ent)
    out_ent = np.full(n, -1, np.int64); out_ex = np.full(n, -1, np.int64)
    epx = np.full(n, np.nan); xpx = np.full(n, np.nan); rs = np.full(n, -1, np.int64)
    free = -1
    for q in range(n):
        i = ent[q]
        if i <= free or i > end_idx or not (dist[q] > 0):
            continue
        sd = side[q]; e = o[i]
        stop = e - sd * dist[q]; tgt = e + sd * rr * dist[q]
        last = min(end_idx, i + max_hold - 1)
        j = i; done = False
        while j <= last:
            if j > i and not contig[j]:
                xpx[q] = c[j - 1]; rs[q] = 4; out_ex[q] = j - 1; done = True; break
            if j > i and ((sd == 1 and o[j] <= stop) or (sd == -1 and o[j] >= stop)):
                xpx[q] = o[j]; rs[q] = 1; out_ex[q] = j; done = True; break
            if (sd == 1 and l[j] <= stop) or (sd == -1 and h[j] >= stop):
                xpx[q] = stop; rs[q] = 0; out_ex[q] = j; done = True; break
            if (sd == 1 and h[j] >= tgt * (1 + through)) or (sd == -1 and l[j] <= tgt * (1 - through)):
                xpx[q] = tgt; rs[q] = 2; out_ex[q] = j; done = True; break
            j += 1
        if not done:
            if last == end_idx or last + 1 >= len(o) or not contig[last + 1]:
                xpx[q] = c[last]; rs[q] = 4; out_ex[q] = last
            else:
                xpx[q] = o[last + 1]; rs[q] = 3; out_ex[q] = last + 1
        out_ent[q] = i; epx[q] = e; free = out_ex[q]
    return out_ent, out_ex, epx, xpx, rs


def run(sym, m1, bars, sig, stop_kind, start, end, tf_minutes, fund=None, side_override=None):
    """sig: 周期 K 线上的方向数组。返回逐笔交易表。"""
    from ema_data import stop_distance
    side = sig if side_override is None else side_override
    t = bars["time"].to_numpy()
    in_rng = (t >= np.datetime64(pd.Timestamp(start))) & (t <= np.datetime64(pd.Timestamp(end)))
    nxt_ok = np.zeros(len(bars), bool)
    nxt_ok[:-1] = bars["contig"].to_numpy()[1:] & in_rng[1:]
    idx = np.flatnonzero((side != 0) & in_rng & nxt_ok)
    if len(idx) == 0:
        return pd.DataFrame()
    dist_all = stop_distance(bars, side, stop_kind)
    ent = bars["m1_first"].to_numpy()[idx + 1]
    ot = m1["open_time"].to_numpy()
    end_idx = int(np.searchsorted(ot, pd.Timestamp(end).value // 1_000_000, side="right") - 1)
    oe, ox, epx, xpx, rs = kernel(m1["open"].to_numpy(), m1["high"].to_numpy(), m1["low"].to_numpy(),
                                  m1["close"].to_numpy(), m1["contig"].to_numpy(), ent, side[idx].astype(np.int64),
                                  dist_all[idx], E.MAX_HOLD_BARS * tf_minutes, end_idx, E.RR, E.TP_THROUGH)
    k = oe >= 0
    sd = side[idx][k].astype(int); d = dist_all[idx][k]; rs = rs[k]
    tr = pd.DataFrame({"symbol": sym, "side": sd, "sig_bar": idx[k], "entry_time": pd.to_datetime(ot[oe[k]], unit="ms"),
                       "exit_time": pd.to_datetime(ot[ox[k]] + np.where(rs[...] == 3, 0, E.BAR_MS), unit="ms"),
                       "entry_price": epx[k], "exit_price": xpx[k], "dist": d, "reason": [REASONS[r] for r in rs],
                       "minutes": ox[k] - oe[k] + 1})
    tr["stop_pct"] = tr.dist / tr.entry_price
    tr["gross"] = tr.side * (tr.exit_price / tr.entry_price - 1)
    exit_cost = np.select([rs == 2, (rs == 0) | (rs == 1)], [E.MAKER_FEE, E.TAKER_FEE + E.STOP_SLIPPAGE],
                          E.TAKER_FEE + E.MKT_SLIPPAGE)
    tr["cost"] = E.TAKER_FEE + E.ENTRY_SLIPPAGE + exit_cost
    if fund is not None:
        ft = fund["time"].to_numpy(); fc = np.concatenate([[0.0], np.cumsum(fund["rate"].to_numpy())])
        a = np.searchsorted(ft, ot[oe[k]], side="right"); b = np.searchsorted(ft, ot[ox[k]] + E.BAR_MS, side="right")
        tr["funding"] = -tr.side * (fc[b] - fc[a])
    else:
        tr["funding"] = 0.0
    tr["net"] = tr.gross - tr.cost + tr.funding
    tr["R"] = tr.net / tr.stop_pct
    tr["weight"] = np.minimum(E.RISK_PER_TRADE / tr.stop_pct, E.MAX_NOTIONAL)
    tr["pnl"] = tr.weight * tr.net
    return tr


def lag(bars, tr, look=50):
    """诊断（使用未来数据，仅用于衡量滞后）：入场时，前 look 根的极值 → 后 look 根的极值 这段行情已走过的比例。"""
    lo = bars["low"].to_numpy(); hi = bars["high"].to_numpy(); n = len(bars)
    out = np.full(len(tr), np.nan)
    for q, (t, sd, e) in enumerate(zip(tr.sig_bar.to_numpy(), tr.side.to_numpy(), tr.entry_price.to_numpy())):
        a, b = max(0, t - look), min(n, t + 1 + look)
        if b - t - 1 < look:
            continue
        if sd == 1:
            p0 = lo[a:t + 1].min(); p1 = hi[t + 1:b].max()
            out[q] = (e - p0) / (p1 - p0) if p1 > e else np.nan
        else:
            p0 = hi[a:t + 1].max(); p1 = lo[t + 1:b].min()
            out[q] = (p0 - e) / (p0 - p1) if p1 < e else np.nan
    return out


def summarize(tr: pd.DataFrame, start, end, full=False) -> dict:
    if tr is None or len(tr) == 0:
        return {"trades": 0}
    days = (pd.Timestamp(end) - pd.Timestamp(start)).total_seconds() / 86400
    tr = tr.sort_values("exit_time")
    pnl = tr.pnl.to_numpy(); R = tr.R.to_numpy()
    eq = np.concatenate([[0.0], np.cumsum(pnl)])
    mdd = float(np.max(np.maximum.accumulate(eq) - eq))
    pos_s, neg_s = pnl[pnl > 0].sum(), -pnl[pnl < 0].sum()
    out = {"trades": int(len(tr)), "trades_per_day": round(len(tr) / days, 2),
           "win_rate": round(float((tr.reason == "tp").mean()), 4),
           "avg_R": round(float(R.mean()), 4), "avg_R_gross": round(float((tr.gross / tr.stop_pct).mean()), 4),
           "avg_cost_R": round(float((tr.cost / tr.stop_pct).mean()), 4),
           "portfolio_net_return_pct": round(float(pnl.sum() * 100), 2),
           "portfolio_max_drawdown_pct": round(mdd * 100, 2),
           "profit_factor": round(float(pos_s / neg_s), 3) if neg_s > 0 else None}
    if not full:
        return out
    srt = np.sort(pnl)[::-1]
    side = lambda x: {"trades": int(len(x)), "win_rate": round(float((x.reason == "tp").mean()), 4),  # noqa: E731
                      "avg_R": round(float(x.R.mean()), 4), "pnl_pct": round(float(x.pnl.sum() * 100), 2)} if len(x) else {"trades": 0}
    q = tr.assign(q=tr.exit_time.dt.to_period("Q").astype(str))
    out.update({
        "median_stop_pct": round(float(tr.stop_pct.median() * 100), 3),
        "median_hold_hours": round(float(tr.minutes.median() / 60), 1),
        "worst_trade_R": round(float(R.min()), 2), "best_trade_R": round(float(R.max()), 2),
        "max_consecutive_losses": int(max(len(x) for x in "".join("L" if v <= 0 else "W" for v in pnl).split("W"))),
        "portfolio_net_excl_top10_pct": round(float((pnl.sum() - srt[:10].sum()) * 100), 2),
        "avg_weight": round(float(tr.weight.mean()), 3),
        "long": side(tr[tr.side == 1]), "short": side(tr[tr.side == -1]),
        "by_symbol": {s: side(x) for s, x in tr.groupby("symbol")},
        "exit_reasons": tr.reason.value_counts().to_dict(),
        "by_quarter_pnl_pct": {k: round(float(x.pnl.sum() * 100), 2) for k, x in q.groupby("q")},
    })
    return out
