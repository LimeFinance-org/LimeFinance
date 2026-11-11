"""大盘压力特征与成交单数据集。

大盘面板（12 个主流币，2022-01 起，逐分钟）：每个币的 M 分钟对数收益除以 σ·√M（σ = 1 分钟 ATR%，1 天平滑），
- btc_zM：BTC 的 z 值；mkt_zM：12 个币 z 值的平均；breadth5：z5 < −1.5 的币占比。
全部在第 t−1 分钟收盘时可知；挂单在 t−1 收盘时放出、只对第 t 分钟有效，所以成交单使用 entry_time 前一分钟的面板值。
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd

import opt_dev as O
import pf_trades as P

WINDOWS = (1, 5, 15, 60)
BASE = (24.0, 0.8, 1.0, 120, "none")
CACHE = P.ROOT / "data"


def market_panel() -> pd.DataFrame:
    p = CACHE / "market_panel.parquet"
    if p.exists():
        return pd.read_parquet(p)
    cols = {}
    for s in P.ORIG:
        df, _ = O.load(s, "orig12")
        lc = np.log(df.close); sig = df.sigma_pct
        x = pd.DataFrame({"open_time": df.open_time})
        for m in WINDOWS:
            x[f"z{m}"] = ((lc - lc.shift(m)) / (sig * np.sqrt(m))).astype(np.float32)
        cols[s] = x.set_index("open_time")
    idx = cols["BTCUSDT"].index
    out = pd.DataFrame(index=idx)
    for m in WINDOWS:
        zz = pd.concat([cols[s][f"z{m}"].reindex(idx) for s in P.ORIG], axis=1)
        out[f"btc_z{m}"] = cols["BTCUSDT"][f"z{m}"]
        out[f"mkt_z{m}"] = zz.mean(axis=1).astype(np.float32)
        if m == 5:
            out["breadth5"] = (zz < -1.5).mean(axis=1).astype(np.float32)
    out = out.reset_index()
    out.to_parquet(p, index=False)
    return out


def universes(include_holdout3=False):
    u = [(s, "orig12", "2022-03-13") for s in P.ORIG] + [(s, "new14", "2025-01-01") for s in P.NEW] + \
        [(s, "nb24", "2025-01-01") for s in json.loads((P.ROOT / "newbatch" / "selected.json").read_text())["selected"]] + \
        [(s, "holdout2", "2025-01-01") for s in json.loads((P.ROOT / "holdout2" / "selected.json").read_text())["selected"]]
    if include_holdout3:
        u = [(s, "holdout3", "2025-01-01") for s in json.loads((P.ROOT / "holdout3" / "selected.json").read_text())["selected"]]
    return u


def attach(tr: pd.DataFrame, panel: pd.DataFrame) -> pd.DataFrame:
    key = (tr.entry_time.astype("datetime64[ns]").astype("int64") // 10**6 - 60_000).to_numpy()   # 毫秒；显式转 ns 避免单位歧义
    f = panel.set_index("open_time").reindex(key)
    for c in f.columns:
        tr[c] = f[c].to_numpy()
    return tr


def fills(unis, through=None) -> pd.DataFrame:
    """基准参数（24σ / 0.8 / 1.0 / 120 分钟，只挂买单）的全部成交单 + 挂单时的大盘特征与本币前 5/15 分钟 z 值。"""
    panel = market_panel(); parts = []
    for sym, uni, start in unis:
        df, fund = O.load(sym, uni if uni != "holdout3" else "holdout3")
        tr = O.run_cfg(df, fund, *BASE, start, "2026-10-31 23:59", through=through)
        if not len(tr):
            continue
        lc = np.log(df.close)
        i = np.searchsorted(df.time.to_numpy(), tr.entry_time.to_numpy()) - 1
        for m in (5, 15):
            z = ((lc - lc.shift(m)) / (df.sigma_pct * np.sqrt(m))).to_numpy()
            tr[f"own_z{m}"] = z[i]
        parts.append(attach(tr, panel).assign(universe=uni))
    return pd.concat(parts, ignore_index=True)


# ------------------------------------------------------------------ 留出数据的加载与规则
BAND_LO, BAND_HI = -6.0, -0.5        # 只在 BAND_LO < mkt_z15 ≤ BAND_HI 时挂单（在 dev 上确定，见 mk/dev_summary.json）
BRK_K, BRK_W = 3, 240                # 熔断：过去 240 分钟内已有 ≥3 个币被扎穿挂单价（不论是否真的挂单）则不接
HOLD_TIME_DIR = P.LF / "strategy_ema_ribbon" / "data" / "hold_time"


def _prep(sym: str, kpath, fpath) -> tuple[pd.DataFrame, pd.DataFrame | None]:
    """与 opt_dev.load 相同的预处理（σ、连续性、预热、前 60 分钟成交额、4h 标记），用于新目录的数据。"""
    df = pd.read_parquet(kpath, columns=["open_time", "open", "high", "low", "close", "volume", "quote_volume"]).reset_index(drop=True)
    fund = None
    if fpath.exists():
        fund = pd.read_csv(fpath).dropna(); fund["time"] = fund["time"].astype("int64"); fund = fund.sort_values("time").reset_index(drop=True)
    df["time"] = pd.to_datetime(df.open_time, unit="ms"); df["symbol"] = sym
    df["contig"] = df.open_time.diff().fillna(60_000).eq(60_000)
    df["sigma_pct"] = O.sigma_pct(df).astype(np.float64)
    df["valid_feat"] = np.arange(len(df)) >= 10080
    df["qv60"] = df.quote_volume.rolling(60, min_periods=60).mean()
    df["bear4h"] = False
    return df, fund


def load_holdout(sym: str, uni: str):
    if uni == "holdout3":
        d = P.ROOT / "holdout3" / "data"
    elif uni == "time2021":
        d = HOLD_TIME_DIR
    else:
        raise ValueError(uni)
    return _prep(sym, d / f"{sym}_1m.parquet", d / f"{sym}_funding.csv")


def market_panel_2021() -> pd.DataFrame:
    """2020–2021 的大盘面板：同样的 12 个主流币（上线后才计入平均）。"""
    cols = {}
    for s in P.ORIG:
        df, _ = load_holdout(s, "time2021")
        lc = np.log(df.close)
        cols[s] = pd.Series(((lc - lc.shift(15)) / (df.sigma_pct * np.sqrt(15))).to_numpy(), index=df.open_time.to_numpy())
    idx = cols["BTCUSDT"].index
    zz = pd.concat([cols[s].reindex(idx) for s in P.ORIG], axis=1)
    return pd.DataFrame({"open_time": idx, "mkt_z15": zz.mean(axis=1).to_numpy(), "n_coins": zz.notna().sum(axis=1).to_numpy()})


def apply_rule(t: pd.DataFrame) -> pd.DataFrame:
    """熔断（按全部被扎穿的单计数）后，再保留大盘区间内的单。t 需含 mkt_z15、strategy。"""
    from pf_sim import breaker
    b = breaker(t, BRK_K, BRK_W)
    return b[(b.mkt_z15 > BAND_LO) & (b.mkt_z15 <= BAND_HI)]
