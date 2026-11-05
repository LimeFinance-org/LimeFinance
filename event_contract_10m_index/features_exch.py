"""Index-constituent exchange features (Bitstamp USD, OKX USDT; Coinbase already in V2): premium vs Binance index.
Output keyed by (ts, sym); dev (>=2023) and holdout (<2023) saved separately."""
import numpy as np, pandas as pd
from features import DATA, SYMS
RAW = DATA / "raw"
EX = {"bs": ("bitstamp", {"BTCUSDT": "btcusd", "ETHUSDT": "ethusd"}), "okx": ("okx", {"BTCUSDT": "BTC-USDT", "ETHUSDT": "ETH-USDT"})}

def one(sym):
    base = pd.read_parquet(DATA / f"{sym}_1m_v2.parquet", columns=["i_close", "cb_close", "s_close"])
    ic = np.log(base.i_close)
    f = {}
    prems = {"cb": np.log(base.cb_close) - ic}
    for k, (ex, pairs) in EX.items():
        e = pd.read_parquet(RAW / ex / f"{pairs[sym]}.parquet")
        e = e.set_index(e.time.astype("int64") * 1000)
        c = e.close.reindex(base.index).ffill(limit=5)
        v = e.volume.reindex(base.index).fillna(0) * c
        p = np.log(c) - ic
        prems[k] = p
        for w in [60, 1440]:
            f[f"{k}_prem_z_{w}"] = (p - p.rolling(w, min_periods=w // 2).mean()) / p.rolling(w, min_periods=w // 2).std()
        for w in [1, 3, 10]:
            f[f"{k}_prem_chg_{w}"] = p - p.shift(w)
        f[f"{k}_lead_1"] = np.log(c).diff() - ic.diff()
        lv = np.log1p(v)
        f[f"{k}_vol_z_60"] = (lv - lv.rolling(60).mean()) / lv.rolling(60).std()
    # cross-venue: demeaned premia (each venue's premium minus its 1-day mean), then mean/dispersion
    dm = pd.concat({k: p - p.rolling(1440, min_periods=720).mean() for k, p in prems.items()}, axis=1)
    dm["bn"] = np.log(base.s_close) - ic - (np.log(base.s_close) - ic).rolling(1440, min_periods=720).mean()
    f["venue_prem_mean"] = dm.mean(axis=1)
    f["venue_prem_disp"] = dm.std(axis=1)
    f["usd_minus_usdt"] = dm[["cb", "bs"]].mean(axis=1) - dm[["okx", "bn"]].mean(axis=1)
    f["venue_prem_mean_chg_3"] = f["venue_prem_mean"] - f["venue_prem_mean"].shift(3)
    out = pd.DataFrame({k: v.astype("float32") for k, v in f.items()}, index=base.index)
    out["ts"] = pd.to_datetime(out.index, unit="ms"); out["sym"] = np.float32(SYMS.index(sym))
    return out.replace([np.inf, -np.inf], np.nan).reset_index(drop=True)

if __name__ == "__main__":
    df = pd.concat([one(s) for s in SYMS], ignore_index=True)
    df[df.ts >= "2023-01-01"].to_parquet(DATA / "features_exch_dev.parquet")
    df[df.ts < "2023-01-01"].to_parquet(DATA / "features_exch_holdout.parquet")
    print(df.shape, df.isna().mean().round(3).sort_values().tail(5).to_dict())
