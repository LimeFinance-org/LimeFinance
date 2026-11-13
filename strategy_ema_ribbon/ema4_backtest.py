"""v4：短周期入场（3 / 5 / 15 分钟 K 线收盘出信号）+ 1 分钟出场。

入场：信号 K 线收盘 → 下一根周期 K 线第一分钟开盘市价成交（taker + 滑点）；每个币同时一笔，持仓中的新信号忽略。
初始止损：入场价 ∓ k × ATR(入场周期)，每分钟检查（跳空按开盘价）。
出场模式（全部在 1 分钟上判断；“收盘出信号 → 下一分钟开盘市价平仓”）：
- tp3R      ：止盈 = 入场 ± 3 × 止损距离（限价，需穿过 0.02%，maker）；
- flip1m    ：1 分钟 EMA34 由上向下穿 EMA60（多单；空单对称）；
- trail1m   ：浮盈曾达到 1 × 止损距离后，1 分钟收盘跌破 1 分钟 EMA34（多单；空单对称）；
- tp3R_flip ：tp3R 与 flip1m 先到者。
同一分钟先止损后止盈；最长持仓 MAX_HOLD_BARS × 周期分钟，到期下一分钟开盘平仓；1m 缺口或区间结束按收盘平仓。
1 分钟 EMA 在全部 1m 收盘价上递推，只用已收盘数据。
"""
from __future__ import annotations

import sys

import numpy as np
import pandas as pd

import ema_config as E

sys.path.insert(0, str(E.ROOT.parent / "strategy_fast_move_ml"))
from labeling import njit  # noqa: E402

EXITS = ["tp3R", "flip1m", "trail1m", "tp3R_flip"]
REASONS = ["stop", "stop_gap", "tp", "timeout", "forced_end", "exit_1m"]
MAX_HOLD_BARS = 200


@njit(cache=True)
def kernel(o, h, l, c, contig, e34, e60, w0, side, dist, mode, max_hold, end_idx, rr, through):
    n = len(w0)
    oe = np.full(n, -1, np.int64); ox = np.full(n, -1, np.int64)
    epx = np.full(n, np.nan); xpx = np.full(n, np.nan); rs = np.full(n, -1, np.int64)
    free = -1
    use_tp = mode == 0 or mode == 3; use_flip = mode == 1 or mode == 3; use_trail = mode == 2
    for q in range(n):
        j = w0[q]; sd = side[q]; d = dist[q]
        if j <= free or j > end_idx or not (d > 0):
            continue
        e = o[j]; stop = e - sd * d; tgt = e + sd * rr * d
        last = min(end_idx, j + max_hold - 1)
        armed = False; done = False; k = j
        while k <= last:
            if k > j and not contig[k]:
                xpx[q] = c[k - 1]; rs[q] = 4; ox[q] = k - 1; done = True; break
            if k > j and ((sd == 1 and o[k] <= stop) or (sd == -1 and o[k] >= stop)):
                xpx[q] = o[k]; rs[q] = 1; ox[q] = k; done = True; break
            if (sd == 1 and l[k] <= stop) or (sd == -1 and h[k] >= stop):
                xpx[q] = stop; rs[q] = 0; ox[q] = k; done = True; break
            if use_tp and ((sd == 1 and h[k] >= tgt * (1 + through)) or (sd == -1 and l[k] <= tgt * (1 - through))):
                xpx[q] = tgt; rs[q] = 2; ox[q] = k; done = True; break
            if (sd == 1 and h[k] >= e + d) or (sd == -1 and l[k] <= e - d):
                armed = True
            sig = False
            if use_flip and k > j:
                if sd == 1 and e34[k] < e60[k] and e34[k - 1] >= e60[k - 1]:
                    sig = True
                if sd == -1 and e34[k] > e60[k] and e34[k - 1] <= e60[k - 1]:
                    sig = True
            if use_trail and armed:
                if (sd == 1 and c[k] < e34[k]) or (sd == -1 and c[k] > e34[k]):
                    sig = True
            if sig:
                if k + 1 <= end_idx and contig[k + 1]:
                    xpx[q] = o[k + 1]; rs[q] = 5; ox[q] = k + 1
                else:
                    xpx[q] = c[k]; rs[q] = 4; ox[q] = k
                done = True; break
            k += 1
        if not done:
            if last == end_idx or last + 1 >= len(o) or not contig[last + 1]:
                xpx[q] = c[last]; rs[q] = 4; ox[q] = last
            else:
                xpx[q] = o[last + 1]; rs[q] = 3; ox[q] = last + 1
        oe[q] = j; epx[q] = e; free = ox[q]
    return oe, ox, epx, xpx, rs


def prepare_1m(m1: pd.DataFrame) -> dict:
    c = m1["close"]
    return {"o": m1["open"].to_numpy(), "h": m1["high"].to_numpy(), "l": m1["low"].to_numpy(), "c": c.to_numpy(),
            "contig": m1["contig"].to_numpy(), "t": m1["open_time"].to_numpy(),
            "e34": c.ewm(span=34, adjust=False).mean().to_numpy(), "e60": c.ewm(span=60, adjust=False).mean().to_numpy()}


def run(sym, P, bars, side, dist, exit_mode, start, end, tf_minutes, fund=None):
    t = bars["time"].to_numpy()
    in_rng = (t >= np.datetime64(pd.Timestamp(start))) & (t <= np.datetime64(pd.Timestamp(end)))
    nxt_ok = np.zeros(len(bars), bool); nxt_ok[:-1] = bars["contig"].to_numpy()[1:] & in_rng[1:]
    idx = np.flatnonzero((side != 0) & in_rng & nxt_ok & ~np.isnan(dist))
    if len(idx) == 0:
        return pd.DataFrame()
    w0 = bars["m1_first"].to_numpy()[idx + 1]
    ot = P["t"]; end_idx = int(np.searchsorted(ot, pd.Timestamp(end).value // 1_000_000, side="right") - 1)
    oe, ox, epx, xpx, rs = kernel(P["o"], P["h"], P["l"], P["c"], P["contig"], P["e34"], P["e60"], w0,
                                  side[idx].astype(np.int64), dist[idx], EXITS.index(exit_mode), MAX_HOLD_BARS * tf_minutes,
                                  end_idx, E.RR, E.TP_THROUGH)
    k = oe >= 0
    if not k.any():
        return pd.DataFrame()
    rs = rs[k]; sd = side[idx][k].astype(int)
    tr = pd.DataFrame({"symbol": sym, "side": sd, "entry_time": pd.to_datetime(ot[oe[k]], unit="ms"),
                       "exit_time": pd.to_datetime(ot[ox[k]] + np.where((rs == 3) | (rs == 5), 0, E.BAR_MS), unit="ms"),
                       "entry_price": epx[k], "exit_price": xpx[k], "dist": dist[idx][k], "reason": [REASONS[r] for r in rs],
                       "minutes": ox[k] - oe[k] + 1})
    tr["stop_pct"] = tr.dist / tr.entry_price
    tr["gross"] = tr.side * (tr.exit_price / tr.entry_price - 1)
    exit_cost = np.select([rs == 2, (rs == 0) | (rs == 1)], [E.MAKER_FEE, E.TAKER_FEE + E.STOP_SLIPPAGE], E.TAKER_FEE + E.MKT_SLIPPAGE)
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
