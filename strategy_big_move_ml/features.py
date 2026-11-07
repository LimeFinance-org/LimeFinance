"""数据加载与因果特征。

规则
- 第 t 行的特征只使用 open_time ≤ t 的已收盘 K 线（即在 t 收盘时可见的信息）。
- 资金费率只使用结算时间 ≤ t 收盘时间的记录。
- 每个连续数据段独立计算滚动特征；段开头的预热期特征不完整，标记 valid_feat=False。
- 所有特征都是无量纲的（收益率、ATR 倍数、比率），以便多个币种合并训练。
- BTC 背景特征按同一 open_time 对齐（同一时刻已收盘），为其它币种提供大盘环境。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

import config as C
from labeling import atr_pct

WARMUP_BARS = 24 * 30 + 1   # 最长回看 720 根


def load_klines(symbol: str) -> pd.DataFrame:
    df = pd.read_csv(C.DATA_DIR / f"{symbol}_{C.INTERVAL}.csv")
    df["time"] = pd.to_datetime(df["open_time"], unit="ms")
    df["close_ms"] = df["open_time"] + C.BAR_MS  # 收盘时刻（下一根开盘）
    gap = df["open_time"].diff().fillna(C.BAR_MS) != C.BAR_MS
    df["segment"] = gap.cumsum()
    df["symbol"] = symbol
    return df.reset_index(drop=True)


def load_funding(symbol: str) -> pd.DataFrame | None:
    p = C.DATA_DIR / f"{symbol}_funding.csv"
    if not p.exists():
        return None
    f = pd.read_csv(p).dropna()
    f["time"] = f["time"].astype("int64")
    return f.sort_values("time").reset_index(drop=True)


def _rsi(close: pd.Series, n: int) -> pd.Series:
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


def _segment_features(g: pd.DataFrame) -> pd.DataFrame:
    c, h, l, o, v = g["close"], g["high"], g["low"], g["open"], g["volume"]
    lc = np.log(c)
    f = pd.DataFrame(index=g.index)
    a24 = atr_pct(g, 24)
    a168 = atr_pct(g, 168)
    f["atr24"] = a24
    f["atr168"] = a168
    f["atr_ratio"] = a24 / a168
    f["atr14"] = atr_pct(g, 14)
    for k in (1, 3, 6, 12, 24, 48, 96, 168, 336, 720):
        f[f"ret_{k}"] = lc - lc.shift(k)
        f[f"ret_{k}_atr"] = f[f"ret_{k}"] / (a24 * np.sqrt(k))
    r1 = lc.diff()
    f["vol24"] = r1.rolling(24).std()
    f["vol168"] = r1.rolling(168).std()
    f["vol_ratio"] = f["vol24"] / f["vol168"]
    f["skew168"] = r1.rolling(168).skew()
    for n in (20, 50, 100, 200, 500):
        ema = c.ewm(span=n, adjust=False, min_periods=n).mean()
        f[f"ema{n}_dist"] = (c / ema - 1) / a24
        f[f"ema{n}_slope"] = (ema / ema.shift(12) - 1) / a24
    e20 = c.ewm(span=20, adjust=False).mean(); e50 = c.ewm(span=50, adjust=False).mean()
    e200 = c.ewm(span=200, adjust=False).mean()
    f["ema20_50"] = (e20 / e50 - 1) / a24
    f["ema50_200"] = (e50 / e200 - 1) / a24
    f["rsi14"] = _rsi(c, 14)
    f["rsi56"] = _rsi(c, 56)
    f["rsi14_d"] = f["rsi14"].diff(6)
    m20 = c.rolling(20).mean(); s20 = c.rolling(20).std()
    f["bb_pos"] = (c - m20) / (2 * s20)
    f["bb_width"] = (4 * s20 / m20) / a24
    for n in (24, 72, 168, 720):
        hh = h.rolling(n).max(); ll = l.rolling(n).min()
        f[f"rng_pos_{n}"] = (c - ll) / (hh - ll)
        f[f"dd_{n}"] = (c / hh - 1) / a24
        f[f"ru_{n}"] = (c / ll - 1) / a24
        f[f"hh_age_{n}"] = h.rolling(n).apply(lambda x: len(x) - 1 - np.argmax(x), raw=True) / n
        f[f"ll_age_{n}"] = l.rolling(n).apply(lambda x: len(x) - 1 - np.argmin(x), raw=True) / n
    lv = np.log1p(v)
    f["vol_z24"] = (lv - lv.rolling(168).mean()) / lv.rolling(168).std()
    f["vol_ratio_24_168"] = v.rolling(24).mean() / v.rolling(168).mean()
    tb = g["taker_buy_volume"] / v.replace(0, np.nan)
    f["taker_buy"] = tb
    f["taker_buy_24"] = tb.rolling(24).mean()
    f["taker_buy_168"] = tb.rolling(168).mean()
    f["count_ratio"] = g["count"].rolling(24).mean() / g["count"].rolling(168).mean()
    rng = (h - l).replace(0, np.nan)
    f["body"] = (c - o) / rng
    f["upper_wick"] = (h - np.maximum(c, o)) / rng
    f["lower_wick"] = (np.minimum(c, o) - l) / rng
    f["bar_range_atr"] = (h - l) / c / a24
    ok = np.arange(len(g)) >= WARMUP_BARS
    f["valid_feat"] = ok
    return f


def add_funding(df: pd.DataFrame, fund: pd.DataFrame | None) -> pd.DataFrame:
    if fund is None:
        df["fund_last"] = np.nan; df["fund_mean3"] = np.nan; df["fund_mean21"] = np.nan
        return df
    fund = fund.copy()
    fund["mean3"] = fund["rate"].rolling(3, min_periods=1).mean()
    fund["mean21"] = fund["rate"].rolling(21, min_periods=1).mean()
    # 只用结算时刻 ≤ K 线收盘时刻的资金费率
    m = pd.merge_asof(
        df[["close_ms"]].reset_index(), fund.rename(columns={"time": "close_ms"}),
        on="close_ms", direction="backward",
    ).set_index("index")
    df["fund_last"] = m["rate"]
    df["fund_mean3"] = m["mean3"]
    df["fund_mean21"] = m["mean21"]
    return df


def build_symbol(symbol: str) -> pd.DataFrame:
    df = load_klines(symbol)
    feats = pd.concat([_segment_features(g) for _, g in df.groupby("segment", sort=True)])
    df = pd.concat([df, feats.loc[df.index]], axis=1)
    df = add_funding(df, load_funding(symbol))
    df["hour"] = df["time"].dt.hour
    df["dow"] = df["time"].dt.dayofweek
    return df


BTC_CTX_COLS = ["ret_24", "ret_168", "ret_720", "rng_pos_168", "ema50_200", "atr_ratio", "vol_ratio"]


def add_btc_context(df: pd.DataFrame, btc: pd.DataFrame) -> pd.DataFrame:
    ctx = btc[["open_time"] + BTC_CTX_COLS].rename(columns={c: f"btc_{c}" for c in BTC_CTX_COLS})
    out = df.merge(ctx, on="open_time", how="left").copy()
    out["rel_ret_24"] = out["ret_24"] - out["btc_ret_24"]
    out["rel_ret_168"] = out["ret_168"] - out["btc_ret_168"]
    return out


NON_FEATURES = {
    "open_time", "open", "high", "low", "close", "volume", "close_time", "quote_volume",
    "count", "taker_buy_volume", "taker_buy_quote_volume", "time", "close_ms", "segment",
    "symbol", "valid_feat", "entry", "exit_long", "exit_short", "leg_dir", "leg_big",
    "leg_progress", "leg_end_time", "split",
}


def feature_columns(df: pd.DataFrame) -> list[str]:
    return [c for c in df.columns if c not in NON_FEATURES]
