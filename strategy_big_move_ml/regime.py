"""v3：震荡行情度量（只用已收盘 K 线，每个连续数据段独立计算）。

统一成 chop_score：数值越大越震荡。
- er{N}   : Kaufman 效率比 |C - C[N]| / Σ|ΔC|，chop = -ER
- chop{N} : Choppiness Index 100·log10(ΣTR / (最高-最低)) / log10(N)，chop = CHOP
- adx{N}  : Wilder ADX（周期 N），chop = -ADX
"""
from __future__ import annotations

import numpy as np
import pandas as pd

INDICATORS = ["er72", "er168", "chop72", "chop168", "adx24", "adx72"]


def _seg(g: pd.DataFrame) -> pd.DataFrame:
    c, h, l = g["close"], g["high"], g["low"]
    prev = c.shift(1)
    tr = pd.concat([h - l, (h - prev).abs(), (l - prev).abs()], axis=1).max(axis=1)
    out = pd.DataFrame(index=g.index)
    for n in (72, 168):
        path = c.diff().abs().rolling(n).sum()
        out[f"er{n}"] = -((c - c.shift(n)).abs() / path)
        rng = h.rolling(n).max() - l.rolling(n).min()
        out[f"chop{n}"] = 100 * np.log10(tr.rolling(n).sum() / rng) / np.log10(n)
    for n in (24, 72):
        up, dn = h.diff(), -l.diff()
        pdm = pd.Series(np.where((up > dn) & (up > 0), up, 0.0), index=g.index)
        mdm = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), index=g.index)
        a = 1 / n
        atr = tr.ewm(alpha=a, adjust=False, min_periods=n).mean()
        pdi = 100 * pdm.ewm(alpha=a, adjust=False, min_periods=n).mean() / atr
        mdi = 100 * mdm.ewm(alpha=a, adjust=False, min_periods=n).mean() / atr
        dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
        out[f"adx{n}"] = -dx.ewm(alpha=a, adjust=False, min_periods=n).mean()
    return out


def chop_scores(data: pd.DataFrame) -> pd.DataFrame:
    """对 dataset（多币种）计算各 chop_score，按原索引返回。"""
    parts = []
    for _, g in data.groupby(["symbol", "segment"], sort=False):
        parts.append(_seg(g.sort_values("time")))
    return pd.concat(parts).loc[data.index]
