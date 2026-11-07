"""第一步：在历史数据中标记大涨/大跌。

做法
1. 自适应 ZigZag：反转阈值 thr = max(ZIGZAG_MIN_PCT, ZIGZAG_ATR_MULT × ATR%)，
   用最高/最低价寻找交替的波段高点与低点（标注允许使用未来数据，特征不允许）。
2. 相邻两个摆动点组成一段行情；幅度 ≥ BIG_MOVE_MIN_PCT 且 ≥ BIG_MOVE_ATR_MULT × 起点 ATR%
   的上涨段标为“大涨”，下跌段标为“大跌”。
3. 逐 K 线生成训练标签（以 K 线收盘价衡量已走完的进度 p）：
   - entry = 1（做多区）：处于大涨段，且 p ≤ ENTRY_ZONE_FRAC；
   - entry = 2（做空区）：处于大跌段，且 p ≤ ENTRY_ZONE_FRAC；
   - entry = 0：其他；
   - exit_long = 1：处于下跌段，或处于上涨段且 p ≥ EXIT_ZONE_FRAC（多单该走了）；
   - exit_short = 1：处于上涨段，或处于下跌段且 p ≥ EXIT_ZONE_FRAC。
   最后一段尚未确认的行情标签为 NaN，不参与训练。

ZigZag 在每个连续数据段（segment）内独立计算，不跨数据缺口。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

import config as C


def atr_pct(df: pd.DataFrame, n: int) -> pd.Series:
    prev = df["close"].shift(1)
    tr = pd.concat(
        [df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()], axis=1
    ).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False, min_periods=n).mean() / df["close"]


def zigzag(high: np.ndarray, low: np.ndarray, thr: np.ndarray) -> list[tuple[int, int]]:
    """返回已确认的摆动点 [(index, +1 高点 / -1 低点), ...]。"""
    n = len(high)
    if n < 2:
        return []
    pivots: list[tuple[int, int]] = []
    hi_i = lo_i = 0
    trend = 0  # 0 未定, +1 追踪高点, -1 追踪低点
    for t in range(1, n):
        if trend == 0:
            if high[t] > high[hi_i]:
                hi_i = t
            if low[t] < low[lo_i]:
                lo_i = t
            if high[hi_i] >= low[lo_i] * (1 + thr[lo_i]) and lo_i < hi_i:
                pivots.append((lo_i, -1)); trend = 1
            elif low[lo_i] <= high[hi_i] * (1 - thr[hi_i]) and hi_i < lo_i:
                pivots.append((hi_i, 1)); trend = -1
        elif trend == 1:
            if high[t] >= high[hi_i]:
                hi_i = t
            elif low[t] <= high[hi_i] * (1 - thr[hi_i]):
                pivots.append((hi_i, 1)); trend = -1; lo_i = t
        else:
            if low[t] <= low[lo_i]:
                lo_i = t
            elif high[t] >= low[lo_i] * (1 + thr[lo_i]):
                pivots.append((lo_i, -1)); trend = 1; hi_i = t
    return pivots


def label_segment(seg: pd.DataFrame) -> tuple[pd.DataFrame, list[dict]]:
    """对一个连续数据段做标注，返回逐 K 线标签和行情段列表。"""
    n = len(seg)
    out = pd.DataFrame(index=seg.index)
    for col in ("entry", "exit_long", "exit_short", "leg_dir", "leg_big", "leg_progress"):
        out[col] = np.nan
    out["leg_end_time"] = pd.NaT
    legs: list[dict] = []

    atr = atr_pct(seg, C.ATR_LEN).bfill().to_numpy()
    if n < C.ATR_LEN * 3 or np.isnan(atr).all():
        return out, legs
    thr = np.maximum(C.ZIGZAG_MIN_PCT, C.ZIGZAG_ATR_MULT * atr)
    hi, lo, cl = seg["high"].to_numpy(), seg["low"].to_numpy(), seg["close"].to_numpy()
    times = seg["time"].to_numpy()
    piv = zigzag(hi, lo, thr)

    entry = np.full(n, np.nan); exl = np.full(n, np.nan); exs = np.full(n, np.nan)
    ldir = np.full(n, np.nan); lbig = np.full(n, np.nan); prog = np.full(n, np.nan)
    lend = np.full(n, np.datetime64("NaT"), dtype="datetime64[ns]")

    for (s, ks), (e, _) in zip(piv[:-1], piv[1:]):
        up = ks == -1  # 从低点出发 → 上涨段
        p0 = lo[s] if up else hi[s]
        p1 = hi[e] if up else lo[e]
        mag = p1 / p0 - 1 if up else 1 - p1 / p0
        big = mag >= C.BIG_MOVE_MIN_PCT and mag >= C.BIG_MOVE_ATR_MULT * atr[s]
        legs.append({
            "start_time": pd.Timestamp(times[s]), "end_time": pd.Timestamp(times[e]),
            "direction": "up" if up else "down", "start_price": p0, "end_price": p1,
            "magnitude": mag, "bars": e - s, "big": bool(big), "atr_pct_start": atr[s],
        })
        # 段内 K 线 [s, e)：在 e 收盘时该段已经结束，e 属于下一段起点
        idx = np.arange(s, e)
        p = (cl[idx] - p0) / (p1 - p0)
        prog[idx] = p
        ldir[idx] = 1 if up else -1
        lbig[idx] = big
        lend[idx] = times[e]
        in_entry = big & (p <= C.ENTRY_ZONE_FRAC)
        entry[idx] = np.where(in_entry, 1 if up else 2, 0)
        late = p >= C.EXIT_ZONE_FRAC
        if up:
            exl[idx] = late.astype(float); exs[idx] = 1.0
        else:
            exs[idx] = late.astype(float); exl[idx] = 1.0

    out["entry"] = entry; out["exit_long"] = exl; out["exit_short"] = exs
    out["leg_dir"] = ldir; out["leg_big"] = lbig; out["leg_progress"] = prog
    out["leg_end_time"] = lend
    return out, legs


def label_symbol(df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    parts, legs = [], []
    for _, seg in df.groupby("segment", sort=True):
        lab, lg = label_segment(seg)
        parts.append(lab); legs.extend(lg)
    return pd.concat(parts).loc[df.index], pd.DataFrame(legs)
