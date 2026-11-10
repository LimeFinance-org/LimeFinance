"""v2 数据：可拼接预热历史的 1m 加载、日线过滤、三种入场、三种止损。全部只用已收盘 K 线。"""
from __future__ import annotations

import numpy as np
import pandas as pd

import ema2_config as C
import ema_data as D


def load_1m(sym: str, group: str | None = None) -> pd.DataFrame:
    """group=None：主数据（2022-01 起），若有 hold_time 数据则在前面拼接，只用于指标预热和时间留出。
    group='hold_coin'：新币数据。"""
    cols = ["open_time", "open", "high", "low", "close", "volume"]
    if group == "hold_coin":
        df = pd.read_parquet(C.DATA_DIR / "hold_coin" / f"{sym}_1m.parquet", columns=cols)
    else:
        parts = []
        p = C.DATA_DIR / "hold_time" / f"{sym}_1m.parquet"
        if p.exists():
            parts.append(pd.read_parquet(p, columns=cols))
        parts.append(pd.read_parquet(D.kline_path(sym), columns=cols))
        df = pd.concat(parts, ignore_index=True).drop_duplicates("open_time").sort_values("open_time")
    df = df.reset_index(drop=True)
    df["contig"] = df["open_time"].diff().fillna(C.BAR_MS).eq(C.BAR_MS)
    return df


def funding(sym: str, group: str | None = None):
    if group == "hold_coin":
        p = C.DATA_DIR / "hold_coin" / f"{sym}_funding.csv"
        if not p.exists():
            return None
        f = pd.read_csv(p).dropna(); f["time"] = f["time"].astype("int64")
        return f.sort_values("time").reset_index(drop=True)
    parts = [x for x in (D.funding(sym),) if x is not None]
    p = C.DATA_DIR / "hold_time" / f"{sym}_funding.csv"
    if p.exists():
        f = pd.read_csv(p).dropna(); f["time"] = f["time"].astype("int64"); parts.append(f)
    if not parts:
        return None
    return pd.concat(parts).drop_duplicates("time").sort_values("time").reset_index(drop=True)


def daily_filter(m1: pd.DataFrame, bars: pd.DataFrame) -> dict[str, np.ndarray]:
    """把“最近一根已收盘日线”的方向映射到每根周期 K 线（按收盘时刻对齐）。返回 +1 / -1 / 0。"""
    d = D.resample(m1, 1440)
    c = d["close"]
    for n in C.EMAS:
        d[f"e{n}"] = c.ewm(span=n, adjust=False, min_periods=n).mean()
    ok = np.arange(len(d)) >= 200
    above = np.where(ok & (c > d["e200"]), 1, np.where(ok & (c < d["e200"]), -1, 0))
    stack = np.where(ok & (d.e34 > d.e60) & (d.e60 > d.e80) & (d.e80 > d.e200), 1,
                     np.where(ok & (d.e34 < d.e60) & (d.e60 < d.e80) & (d.e80 < d.e200), -1, 0))
    dd = pd.DataFrame({"close_ms": d["open_time"] + 1440 * C.BAR_MS, "d1_200": above, "d1_stack": stack})
    tf_ms = int(bars["open_time"].iloc[1] - bars["open_time"].iloc[0]) if len(bars) > 1 else 0
    q = pd.DataFrame({"close_ms": bars["open_time"] + tf_ms})
    m = pd.merge_asof(q, dd.sort_values("close_ms"), on="close_ms", direction="backward")
    return {"none": np.ones(len(bars), np.int8) * 9,   # 9 = 不过滤
            "d1_200": m["d1_200"].fillna(0).to_numpy(np.int8), "d1_stack": m["d1_stack"].fillna(0).to_numpy(np.int8)}


def entries(b: pd.DataFrame) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """返回 {入场方式: (方向, 限价)}；市价入场的限价为 NaN。"""
    s = D.signals(b)
    out = {"M_align": (s["R1_align"], np.full(len(b), np.nan)), "M_pull": (s["R2_pullback"], np.full(len(b), np.nan))}
    e34, e60, e80, e200, c = b.e34, b.e60, b.e80, b.e200, b.close
    bull = (e34 > e60) & (e60 > e80) & (e80 > e200) & (c > e34)
    bear = (e34 < e60) & (e60 < e80) & (e80 < e200) & (c < e34)
    side = np.where(b["valid"].to_numpy(), np.where(bull, 1, np.where(bear, -1, 0)), 0).astype(np.int8)
    out["L_ema34"] = (side, np.where(side != 0, e34.to_numpy(), np.nan))
    return out


def stops(b: pd.DataFrame, side: np.ndarray, ref: np.ndarray, kind: str):
    """返回 (距离, 绝对止损位)：ATR 型给距离、绝对位为 NaN；ema80 型给绝对位，并按 ref（预计入场价）检查 1–5 ATR，超出为 NaN。"""
    atr = b["atr"].to_numpy()
    if kind.startswith("atr"):
        return float(kind[3:]) * atr, np.full(len(b), np.nan)
    lvl = b["e80"].to_numpy() - side * C.EMA80_BUFFER_ATR * atr
    d = side * (ref - lvl)
    ok = (d >= C.STRUCT_MIN_ATR * atr) & (d <= C.STRUCT_MAX_ATR * atr)
    lvl = np.where(ok, lvl, np.nan)
    return np.where(ok, d, np.nan), lvl
