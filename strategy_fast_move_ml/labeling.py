"""第一步：在 1 分钟 K 线中标记“急涨 / 急跌”。

1. σ = 1 分钟 ATR%（按 VOL_LEN 根平滑），作为每个币、每个时期自己的波动尺度。
2. 自适应 ZigZag（反转阈值 max(REV_MIN_PCT, REV_SIGMA·σ)）把行情切成交替的上涨 / 下跌段。
3. 段幅度 ≥ max(BIG_MIN_PCT, BIG_SIGMA·σ起点) 且持续 ≤ MAX_DURATION_MIN 分钟 → 急涨 / 急跌事件。
4. 逐 K 线标签（以收盘价衡量进度 p）：
   entry = 1 / 2：处于急涨 / 急跌段且 p ≤ ENTRY_ZONE_FRAC；否则 0
   exit_long = 1：处于下跌段，或处于上涨段且 p ≥ EXIT_ZONE_FRAC；exit_short 对称
   最后一段未确认的行情为 NaN。

标签允许使用未来数据；特征不允许。每个连续数据段独立计算。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

import config as C

try:
    from numba import njit
except ImportError:  # numba 不可用时退回纯 Python（慢但结果相同）
    def njit(*a, **k):
        return (lambda f: f) if not (a and callable(a[0])) else a[0]


def sigma_pct(df: pd.DataFrame) -> pd.Series:
    prev = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()],
                   axis=1).max(axis=1)
    return tr.ewm(alpha=1 / C.VOL_LEN, adjust=False, min_periods=C.VOL_LEN // 4).mean() / df["close"]


@njit(cache=True)
def zigzag(high, low, thr):
    n = len(high)
    idx = np.empty(n, np.int64); kind = np.empty(n, np.int64); m = 0
    hi_i = 0; lo_i = 0; trend = 0
    for t in range(1, n):
        if trend == 0:
            if high[t] > high[hi_i]:
                hi_i = t
            if low[t] < low[lo_i]:
                lo_i = t
            if high[hi_i] >= low[lo_i] * (1 + thr[lo_i]) and lo_i < hi_i:
                idx[m] = lo_i; kind[m] = -1; m += 1; trend = 1
            elif low[lo_i] <= high[hi_i] * (1 - thr[hi_i]) and hi_i < lo_i:
                idx[m] = hi_i; kind[m] = 1; m += 1; trend = -1
        elif trend == 1:
            if high[t] >= high[hi_i]:
                hi_i = t
            elif low[t] <= high[hi_i] * (1 - thr[hi_i]):
                idx[m] = hi_i; kind[m] = 1; m += 1; trend = -1; lo_i = t
        else:
            if low[t] <= low[lo_i]:
                lo_i = t
            elif high[t] >= low[lo_i] * (1 + thr[lo_i]):
                idx[m] = lo_i; kind[m] = -1; m += 1; trend = 1; hi_i = t
    return idx[:m], kind[:m]


def label_segment(seg: pd.DataFrame):
    n = len(seg)
    entry = np.full(n, np.nan, np.float32); exl = np.full(n, np.nan, np.float32)
    exs = np.full(n, np.nan, np.float32); lend = np.full(n, np.datetime64("NaT"), "datetime64[ns]")
    legs = []
    if n < C.VOL_LEN:
        return entry, exl, exs, lend, legs
    sig = sigma_pct(seg).bfill().to_numpy()
    thr = np.maximum(C.REV_MIN_PCT, C.REV_SIGMA * sig)
    hi, lo, cl = seg["high"].to_numpy(), seg["low"].to_numpy(), seg["close"].to_numpy()
    times = seg["time"].to_numpy()
    pidx, pkind = zigzag(hi, lo, thr)
    for j in range(len(pidx) - 1):
        s, e = int(pidx[j]), int(pidx[j + 1])
        up = pkind[j] == -1
        p0 = lo[s] if up else hi[s]
        p1 = hi[e] if up else lo[e]
        mag = p1 / p0 - 1 if up else 1 - p1 / p0
        dur = e - s
        big = bool(mag >= max(C.BIG_MIN_PCT, C.BIG_SIGMA * sig[s]) and dur <= C.MAX_DURATION_MIN)
        if big:
            legs.append({"start_time": pd.Timestamp(times[s]), "end_time": pd.Timestamp(times[e]),
                         "direction": "up" if up else "down", "start_price": p0, "end_price": p1,
                         "magnitude": mag, "minutes": dur, "sigma_start": sig[s]})
        p = (cl[s:e] - p0) / (p1 - p0)
        entry[s:e] = np.where(big & (p <= C.ENTRY_ZONE_FRAC), 1 if up else 2, 0)
        late = (p >= C.EXIT_ZONE_FRAC).astype(np.float32)
        if up:
            exl[s:e] = late; exs[s:e] = 1.0
        else:
            exs[s:e] = late; exl[s:e] = 1.0
        lend[s:e] = times[e]
    return entry, exl, exs, lend, legs


def label_symbol(df: pd.DataFrame):
    out = pd.DataFrame(index=df.index, columns=["entry", "exit_long", "exit_short"], dtype=np.float32)
    lend = pd.Series(pd.NaT, index=df.index, dtype="datetime64[ns]")
    legs = []
    for _, seg in df.groupby("segment", sort=True):
        e, xl, xs, le, lg = label_segment(seg)
        out.loc[seg.index, "entry"] = e
        out.loc[seg.index, "exit_long"] = xl
        out.loc[seg.index, "exit_short"] = xs
        lend.loc[seg.index] = le
        legs += lg
    out["leg_end_time"] = lend
    return out, pd.DataFrame(legs)
