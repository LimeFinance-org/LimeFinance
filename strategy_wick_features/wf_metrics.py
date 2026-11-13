"""给成交单补上持仓量类指标（币安 data.binance.vision 的 futures/um/daily/metrics，5 分钟一条）。
只下载有成交的日期及其前一天。挂单时刻 T = 成交分钟开盘；只用 create_time ≤ T − 5 分钟的记录（留出发布延迟）。
oi_chg_1h = OI(T) / OI(T − 1h) − 1；oi_chg_24h 同理；top_ls = 大户持仓多空比；glob_ls = 全市场账户多空比；taker_ratio = 主动买 / 主动卖量。"""
from __future__ import annotations

import io
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "strategy_fast_move_ml"))
from fetch_data import _get  # noqa: E402

URL = "https://data.binance.vision/data/futures/um/daily/metrics/{s}/{s}-metrics-{d}.zip"
CACHE = ROOT / "data" / "metrics"
COLS = {"sum_open_interest_value": "oi", "sum_toptrader_long_short_ratio": "top_ls", "count_long_short_ratio": "glob_ls",
        "sum_taker_long_short_vol_ratio": "taker_ratio"}


def day_file(sym, d):
    p = CACHE / sym / f"{d}.parquet"
    if p.exists():
        return pd.read_parquet(p)
    try:
        b = _get(URL.format(s=sym, d=d), retries=3)
    except Exception:
        b = None
    df = pd.DataFrame(columns=["t"] + list(COLS.values()))
    if b is not None:
        with zipfile.ZipFile(io.BytesIO(b)) as z:
            raw = pd.read_csv(io.BytesIO(z.read(z.namelist()[0])))
        df = pd.DataFrame({"t": pd.to_datetime(raw.create_time).astype("datetime64[ns]").astype("int64") // 10**6})
        for c, n in COLS.items():
            df[n] = pd.to_numeric(raw[c], errors="coerce")
    p.parent.mkdir(parents=True, exist_ok=True); df.to_parquet(p, index=False)
    return df


def attach(t: pd.DataFrame) -> pd.DataFrame:
    ent = pd.to_datetime(t.entry_time)
    need = set()
    for s, d in zip(t.symbol, ent.dt.normalize()):
        need.add((s, str(d.date()))); need.add((s, str((d - pd.Timedelta(days=1)).date())))
    with ThreadPoolExecutor(16) as ex:
        res = dict(zip(need, ex.map(lambda x: day_file(*x), need)))
    out = {c: np.full(len(t), np.nan) for c in ("oi_chg_1h", "oi_chg_24h", "top_ls", "glob_ls", "taker_ratio")}
    T = ent.astype("datetime64[ns]").astype("int64").to_numpy() // 10**6 - 5 * 60_000
    for sym, idx in t.groupby("symbol").indices.items():
        days = sorted({d for s, d in need if s == sym})
        m = pd.concat([res[(sym, d)] for d in days if len(res[(sym, d)])] or [pd.DataFrame(columns=["t"])], ignore_index=True)
        if not len(m):
            continue
        m = m.dropna(subset=["oi"]).drop_duplicates("t").sort_values("t"); mt = m.t.to_numpy()
        if not len(mt):
            continue
        k0 = np.searchsorted(mt, T[idx], side="right") - 1
        k1 = np.searchsorted(mt, T[idx] - 3_600_000, side="right") - 1
        k24 = np.searchsorted(mt, T[idx] - 86_400_000, side="right") - 1
        ok0 = (k0 >= 0) & (T[idx] - mt[np.maximum(k0, 0)] <= 15 * 60_000)              # 最近一条不超过 15 分钟前
        oi = m.oi.to_numpy()
        for name, kk in (("oi_chg_1h", k1), ("oi_chg_24h", k24)):
            ok = ok0 & (kk >= 0)
            out[name][idx] = np.where(ok, oi[np.maximum(k0, 0)] / oi[np.maximum(kk, 0)] - 1, np.nan)
        for c in ("top_ls", "glob_ls", "taker_ratio"):
            out[c][idx] = np.where(ok0, m[c].to_numpy()[np.maximum(k0, 0)], np.nan)
    for c, v in out.items():
        t[c] = v
    return t


if __name__ == "__main__":
    f = ROOT / "data" / (sys.argv[1] if len(sys.argv) > 1 else "dev_fills.parquet")
    t = attach(pd.read_parquet(f)); t.to_parquet(f, index=False)
    print(len(t), t[["oi_chg_1h", "oi_chg_24h", "top_ls", "glob_ls", "taker_ratio"]].notna().mean().round(3).to_dict())
