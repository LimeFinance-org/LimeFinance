"""1m → 15m / 1h / 4h 重采样、EMA 与入场信号（全部只用已收盘 K 线）。

- 周期 K 线由完整的 T 根 1m 组成；分钟数不足的 K 线丢弃，并把下一根标记为不连续（contig=False）。
- EMA / ATR 在有效 K 线上递推；信号在 K 线收盘时产生，下一根周期 K 线开盘（= 对应 1m 开盘）进场。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

import ema_config as E


def kline_path(sym):
    for d in E.KLINE_DIRS:
        p = d / f"{sym}_1m.parquet"
        if p.exists():
            return p
    raise FileNotFoundError(sym)


def funding(sym):
    for d in E.FUNDING_DIRS:
        p = d / f"{sym}_funding.csv"
        if p.exists():
            f = pd.read_csv(p).dropna()
            f["time"] = f["time"].astype("int64")
            return f.sort_values("time").reset_index(drop=True)
    return None


def load_1m(sym) -> pd.DataFrame:
    df = pd.read_parquet(kline_path(sym), columns=["open_time", "open", "high", "low", "close", "volume"])
    df["contig"] = df["open_time"].diff().fillna(E.BAR_MS).eq(E.BAR_MS)
    return df.reset_index(drop=True)


def resample(m1: pd.DataFrame, minutes: int) -> pd.DataFrame:
    ms = minutes * E.BAR_MS
    key = (m1["open_time"] // ms) * ms
    g = m1.groupby(key, sort=True)
    bars = pd.DataFrame({"open": g["open"].first(), "high": g["high"].max(), "low": g["low"].min(),
                         "close": g["close"].last(), "volume": g["volume"].sum(), "n": g.size(),
                         "m1_first": g["open_time"].idxmin()})   # 该周期 K 线第一根 1m 的行号（进场用）
    bars.index.name = "open_time"
    bars = bars[bars.n == minutes].reset_index()
    bars["contig"] = bars["open_time"].diff().fillna(ms).eq(ms)
    bars["time"] = pd.to_datetime(bars["open_time"], unit="ms")
    return bars.drop(columns="n")


def indicators(b: pd.DataFrame) -> pd.DataFrame:
    c = b["close"]
    for n in E.EMAS:
        b[f"e{n}"] = c.ewm(span=n, adjust=False, min_periods=n).mean()
    prev = c.shift(1)
    tr = pd.concat([b["high"] - b["low"], (b["high"] - prev).abs(), (b["low"] - prev).abs()], axis=1).max(axis=1)
    b["atr"] = tr.ewm(alpha=1 / E.ATR_LEN, adjust=False, min_periods=E.ATR_LEN).mean()
    b["swing_lo"] = b["low"].rolling(E.SWING_LOOKBACK).min()
    b["swing_hi"] = b["high"].rolling(E.SWING_LOOKBACK).max()
    b["valid"] = np.arange(len(b)) >= 3 * max(E.EMAS)
    return b


def signals(b: pd.DataFrame) -> dict[str, np.ndarray]:
    """返回每种规则的方向数组（+1 多、-1 空、0 无），在 K 线收盘时可知。"""
    c, o, lo, hi = b["close"], b["open"], b["low"], b["high"]
    e34, e60, e80, e200 = b["e34"], b["e60"], b["e80"], b["e200"]
    bull_stack = (e34 > e60) & (e60 > e80) & (e80 > e200)
    bear_stack = (e34 < e60) & (e60 < e80) & (e80 < e200)
    bull_align = bull_stack & (c > e34)
    bear_align = bear_stack & (c < e34)
    out = {}
    # R1：四线刚排成多头 / 空头（用户当前肉眼看的方式）
    r1l = bull_align & ~bull_align.shift(1, fill_value=False)
    r1s = bear_align & ~bear_align.shift(1, fill_value=False)
    out["R1_align"] = np.where(r1l, 1, np.where(r1s, -1, 0))
    # R2：多头排列中回踩 EMA34 后收回（阳线），且未跌破 EMA200；空头对称
    r2l = bull_stack & bull_stack.shift(1, fill_value=False) & (lo <= e34) & (lo > e200) & (c > e34) & (c > o)
    r2s = bear_stack & bear_stack.shift(1, fill_value=False) & (hi >= e34) & (hi < e200) & (c < e34) & (c < o)
    out["R2_pullback"] = np.where(r2l, 1, np.where(r2s, -1, 0))
    # R3：提前——收盘上穿 EMA34，且 EMA34 在 EMA200 之上、EMA34 与 EMA200 都向上；空头对称
    up34 = e34 > e34.shift(3); up200 = e200 > e200.shift(10)
    r3l = (c > e34) & (c.shift(1) <= e34.shift(1)) & (e34 > e200) & up34 & up200
    r3s = (c < e34) & (c.shift(1) >= e34.shift(1)) & (e34 < e200) & ~up34 & ~up200
    out["R3_early"] = np.where(r3l, 1, np.where(r3s, -1, 0))
    for k in out:
        out[k] = np.where(b["valid"].to_numpy(), out[k], 0).astype(np.int8)
    return out


def stop_distance(b: pd.DataFrame, side: np.ndarray, kind: str) -> np.ndarray:
    """信号 K 线收盘时的止损距离（价格单位）；不可用为 NaN。"""
    atr = b["atr"].to_numpy(); c = b["close"].to_numpy()
    if kind.startswith("atr"):
        return float(kind[3:]) * atr
    lo = b["swing_lo"].to_numpy() - E.SWING_BUFFER_ATR * atr
    hi = b["swing_hi"].to_numpy() + E.SWING_BUFFER_ATR * atr
    d = np.where(side == 1, c - lo, np.where(side == -1, hi - c, np.nan))
    d = np.maximum(d, E.MIN_STOP_ATR * atr)
    return np.where(d > E.MAX_STOP_ATR * atr, np.nan, d)
