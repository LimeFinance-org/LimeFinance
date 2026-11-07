"""分钟级因果特征。

- 第 t 行只用 open_time ≤ t 的已收盘 1m K 线；资金费率只用结算时刻 ≤ t 收盘的记录；
- 收益和距离都用该币 σ（1 分钟 ATR%，1 天平滑）归一化，多个币可以合并训练；
- 重点刻画“急涨急跌刚启动”的迹象：短周期涨幅、波动突增、成交量 / 笔数突增、主动买入比例偏离、
  突破近期高低点、BTC 同步异动；
- 小于 FEAT_GAP_MIN 分钟的数据缺口不切断特征计算（滚动窗口按行计算，仍只用过去数据），
  更长的缺口切段并重新预热；回测在任何缺口前都强制平仓（见 backtest.py）。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

import config as C
from labeling import sigma_pct

FEAT_GAP_MIN = 60
WARMUP_BARS = 10080          # 7 天
F32 = np.float32


def load_klines(symbol: str) -> pd.DataFrame:
    df = pd.read_parquet(C.DATA_DIR / f"{symbol}_{C.INTERVAL}.parquet")
    df["time"] = pd.to_datetime(df["open_time"], unit="ms")
    df["close_ms"] = df["open_time"] + C.BAR_MS
    d = df["open_time"].diff().fillna(C.BAR_MS)
    df["segment"] = (d > FEAT_GAP_MIN * C.BAR_MS).cumsum().astype(np.int32)
    df["contig"] = (d == C.BAR_MS).astype(bool)        # 与上一根之间没有缺口
    df["symbol"] = symbol
    return df


def load_funding(symbol: str) -> pd.DataFrame | None:
    p = C.FUNDING_DIR / f"{symbol}_funding.csv"
    if not p.exists():
        return None
    f = pd.read_csv(p).dropna()
    f["time"] = f["time"].astype("int64")
    return f.sort_values("time").reset_index(drop=True)


def _seg(g: pd.DataFrame) -> pd.DataFrame:
    c, h, l, o, v = g["close"], g["high"], g["low"], g["open"], g["volume"]
    lc = np.log(c)
    sig = sigma_pct(g)
    f = {}
    f["sigma"] = sig
    prev = c.shift(1)
    tr = pd.concat([h - l, (h - prev).abs(), (l - prev).abs()], axis=1).max(axis=1) / c
    f["sig_ratio_15"] = tr.ewm(alpha=1 / 15, adjust=False).mean() / sig
    f["sig_ratio_60"] = tr.ewm(alpha=1 / 60, adjust=False).mean() / sig
    f["sig_ratio_240"] = tr.ewm(alpha=1 / 240, adjust=False).mean() / sig
    f["sig_long_ratio"] = sig / sig.rolling(10080, min_periods=1440).mean()
    for k in (1, 3, 5, 15, 30, 60, 240, 1440, 10080):
        f[f"ret_{k}"] = (lc - lc.shift(k)) / (sig * np.sqrt(k))
    r1 = lc.diff()
    f["rv_15_1440"] = r1.rolling(15).std() / r1.rolling(1440).std()
    f["rv_60_1440"] = r1.rolling(60).std() / r1.rolling(1440).std()
    lv = np.log1p(v)
    base_v = v.rolling(1440).mean()
    for k in (1, 5, 15, 60):
        f[f"vol_surge_{k}"] = np.log((v.rolling(k).mean() + 1e-12) / (base_v + 1e-12))
    f["vol_z_5"] = (lv.rolling(5).mean() - lv.rolling(1440).mean()) / lv.rolling(1440).std()
    cnt = g["count"].astype(float)
    f["cnt_surge_5"] = np.log((cnt.rolling(5).mean() + 1) / (cnt.rolling(1440).mean() + 1))
    tb = g["taker_buy_volume"]
    tb_base = tb.rolling(1440).sum() / v.rolling(1440).sum()
    for k in (1, 5, 15, 60):
        f[f"taker_{k}"] = tb.rolling(k).sum() / v.rolling(k).sum().replace(0, np.nan) - tb_base
    for n in (60, 240, 1440):
        hh = h.rolling(n).max(); ll = l.rolling(n).min()
        f[f"rng_pos_{n}"] = (c - ll) / (hh - ll)
        f[f"dist_hi_{n}"] = (c / hh - 1) / sig
        f[f"dist_lo_{n}"] = (c / ll - 1) / sig
        f[f"brk_hi_{n}"] = (c / h.shift(1).rolling(n).max() - 1) / sig
        f[f"brk_lo_{n}"] = (c / l.shift(1).rolling(n).min() - 1) / sig
    for n in (15, 60, 240, 1440):
        ema = c.ewm(span=n, adjust=False, min_periods=n).mean()
        f[f"ema{n}_dist"] = (c / ema - 1) / sig
    rng = (h - l).replace(0, np.nan)
    f["body"] = (c - o) / rng
    f["upper_wick"] = (h - np.maximum(c, o)) / rng
    f["lower_wick"] = (np.minimum(c, o) - l) / rng
    f["bar_range_sig"] = (h - l) / c / sig
    out = pd.DataFrame(f, index=g.index).astype(F32)
    out["valid_feat"] = np.arange(len(g)) >= WARMUP_BARS
    return out


def add_funding(df: pd.DataFrame, fund: pd.DataFrame | None) -> pd.DataFrame:
    if fund is None:
        df["fund_last"] = np.nan; df["fund_mean3"] = np.nan
        return df
    fund = fund.copy()
    fund["mean3"] = fund["rate"].rolling(3, min_periods=1).mean()
    m = pd.merge_asof(df[["close_ms"]].reset_index(), fund.rename(columns={"time": "close_ms"}),
                      on="close_ms", direction="backward").set_index("index")
    df["fund_last"] = m["rate"].astype(F32)
    df["fund_mean3"] = m["mean3"].astype(F32)
    return df


def build_symbol(symbol: str) -> pd.DataFrame:
    df = load_klines(symbol)
    feats = pd.concat([_seg(g) for _, g in df.groupby("segment", sort=True)])
    df = pd.concat([df, feats.loc[df.index]], axis=1)
    df = add_funding(df, load_funding(symbol))
    df["hour"] = df["time"].dt.hour.astype(np.int8)
    df["dow"] = df["time"].dt.dayofweek.astype(np.int8)
    return df


BTC_CTX = ["ret_1", "ret_5", "ret_15", "ret_60", "vol_surge_5", "taker_5", "sig_ratio_15", "brk_hi_240", "brk_lo_240"]


def add_btc_context(df: pd.DataFrame, btc: pd.DataFrame) -> pd.DataFrame:
    ctx = btc[["open_time"] + BTC_CTX].rename(columns={c: f"btc_{c}" for c in BTC_CTX})
    out = df.merge(ctx, on="open_time", how="left")
    out["rel_ret_15"] = (out["ret_15"] - out["btc_ret_15"]).astype(F32)
    out["rel_ret_60"] = (out["ret_60"] - out["btc_ret_60"]).astype(F32)
    return out


NON_FEATURES = {
    "open_time", "open", "high", "low", "close", "volume", "close_time", "quote_volume", "count",
    "taker_buy_volume", "taker_buy_quote_volume", "time", "close_ms", "segment", "contig", "symbol",
    "valid_feat", "entry", "exit_long", "exit_short", "leg_end_time", "split",
}


def feature_columns(df: pd.DataFrame) -> list[str]:
    return [c for c in df.columns if c not in NON_FEATURES]
