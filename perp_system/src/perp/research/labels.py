"""Exit-policy grid labels (PLAN.md 5.3): "how much would this entry have made
under each stop / take-profit / time-stop combination", net of all costs.

A candidate is (symbol, decision bar i, direction d). For every exit policy
pi = (sl_k, tp_m, hold) the label is the net return per unit notional of

  entry  : open[i+1] adjusted by entry slippage, taker fee
  stop   : entry -/+ sl_k * atr  (stop-market, taker, extra slippage, gap -> open)
  target : entry +/- tp_m * stop distance (limit, maker, needs a one-tick trade-through,
           gap -> open with taker fee)
  time   : close of bar i+hold (taker, slippage)
  order  : stop is checked before target inside the same bar (conservative)

These rules are identical to perp.sim.engine (tested in tests/test_labels.py),
so a model trained on these labels is optimising what the backtest will measure.
The kernel uses prefix extremes + binary search so each policy costs O(log hold).
"""
from __future__ import annotations

import numpy as np
from numba import njit

from perp.config import MAKER_FEE, TAKER_FEE

SL_K = np.array([3.0, 5.0, 8.0, 12.0, 20.0])          # stop distance in 1m-ATR units
TP_M = np.array([0.5, 1.0, 1.5, 2.0, 3.0])            # target = tp_m x stop distance
HOLD = np.array([5, 15, 30, 60, 120, 240])            # minutes


@njit(cache=True)
def _first_le(prefix_min, level, n):
    # first index k < n with prefix_min[k] <= level (prefix_min is non-increasing)
    lo, hi = 0, n
    while lo < hi:
        mid = (lo + hi) // 2
        if prefix_min[mid] <= level:
            hi = mid
        else:
            lo = mid + 1
    return lo


@njit(cache=True)
def _first_ge(prefix_max, level, n):
    lo, hi = 0, n
    while lo < hi:
        mid = (lo + hi) // 2
        if prefix_max[mid] >= level:
            hi = mid
        else:
            lo = mid + 1
    return lo


@njit(cache=True)
def label_kernel(o, h, l, c, idx, side, atr, tick, slip_entry, slip_exit, slip_stop,
                 sl_k, tp_m, hold, taker, maker):
    """Returns ret[N, len(sl_k), len(tp_m), len(hold)] (net return per notional, NaN if
    the path is incomplete) and exit_code (0 time, 1 stop, 2 target) of the same shape."""
    N = idx.shape[0]
    S, M, H = sl_k.shape[0], tp_m.shape[0], hold.shape[0]
    maxh = hold.max()
    ret = np.full((N, S, M, H), np.nan)
    code = np.full((N, S, M, H), -1, np.int8)
    T = o.shape[0]
    pmax = np.empty(maxh)
    pmin = np.empty(maxh)
    for n in range(N):
        i = idx[n]
        d = side[n]
        if i + 1 + maxh > T or atr[n] <= 0 or np.isnan(atr[n]):
            continue
        ok = True
        for k in range(maxh):
            if np.isnan(o[i + 1 + k]):
                ok = False
                break
        if not ok:
            continue
        e_ref = o[i + 1]
        entry = e_ref * (1.0 + d * slip_entry[n])
        # adverse / favourable prefix extremes over the holding path (bars i+1 .. i+maxh)
        for k in range(maxh):
            j = i + 1 + k
            adv = l[j] if d > 0 else -h[j]      # lower is worse for both after sign flip
            fav = h[j] if d > 0 else -l[j]
            if k == 0:
                pmin[k] = adv
                pmax[k] = fav
            else:
                pmin[k] = min(pmin[k - 1], adv)
                pmax[k] = max(pmax[k - 1], fav)
        for a in range(S):
            dist = sl_k[a] * atr[n]
            stop = entry - d * dist
            stop_s = stop * d if d > 0 else -stop          # in sign-flipped space
            ks = _first_le(pmin, stop_s, maxh)
            for b in range(M):
                tp = entry + d * tp_m[b] * dist
                tp_s = (tp + tick) if d > 0 else -(tp - tick)   # trade-through by one tick
                kt = _first_ge(pmax, tp_s, maxh)
                for q in range(H):
                    n_h = hold[q]
                    # first bar whose OPEN is already beyond the target (gap); only bars
                    # before the stop bar matter because the stop is checked first
                    lim = ks if ks < n_h else n_h
                    k_gap = n_h
                    for k in range(lim):
                        jo = o[i + 1 + k]
                        if (d > 0 and jo >= tp) or (d < 0 and jo <= tp):
                            k_gap = k
                            break
                    k_tpx = k_gap if k_gap < kt else kt
                    if ks < n_h and ks <= k_tpx:
                        jo = o[i + 1 + ks]
                        ref = min(jo, stop) if d > 0 else max(jo, stop)
                        exit_px = ref * (1.0 - d * slip_stop[n])
                        fee_out = taker
                        cd = 1
                    elif k_tpx < n_h:
                        if k_gap == k_tpx:
                            exit_px = o[i + 1 + k_gap]
                            fee_out = taker
                        else:
                            exit_px = tp
                            fee_out = maker
                        cd = 2
                    else:
                        exit_px = c[i + n_h] * (1.0 - d * slip_exit[n])
                        fee_out = taker
                        cd = 0
                    gross = d * (exit_px - entry) / entry
                    ret[n, a, b, q] = gross - taker - fee_out * exit_px / entry
                    code[n, a, b, q] = cd
    return ret, code


def make_labels(o, h, l, c, idx, side, atr, tick, slip_entry, slip_exit, slip_stop,
                sl_k=SL_K, tp_m=TP_M, hold=HOLD):
    f = lambda x: np.ascontiguousarray(x, dtype=np.float64)
    return label_kernel(f(o), f(h), f(l), f(c), np.asarray(idx, np.int64), np.asarray(side, np.int64),
                        f(atr), float(tick), f(slip_entry), f(slip_exit), f(slip_stop),
                        f(sl_k), f(tp_m), np.asarray(hold, np.int64), TAKER_FEE, MAKER_FEE)
