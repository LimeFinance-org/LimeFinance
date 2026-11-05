"""V2 features = V1 features (features._single) + Coinbase premium + alt-perp breadth + futures metrics.
Built per symbol to limit memory. Rows: 2021-01-02 .. 2026-11-04."""
import gc
import numpy as np, pandas as pd
from features import _single, DATA, SYMS
from build_data_v2 import ALTS

def _extra(df):
    f = {}
    ic = np.log(df.i_close)
    cb = np.log(df.cb_close)
    prem = cb - ic  # Coinbase USD vs Binance USDT index; slow USDT/USD drift removed by z-scores/changes
    for w in [60, 1440]:
        f[f"cb_prem_z_{w}"] = (prem - prem.rolling(w, min_periods=w // 2).mean()) / prem.rolling(w, min_periods=w // 2).std()
    for w in [1, 3, 10, 30]:
        f[f"cb_prem_chg_{w}"] = prem - prem.shift(w)
    f["cb_lead_1"] = cb.diff() - ic.diff()
    lv = np.log1p(df.cb_volume * df.cb_close)
    f["cb_vol_z_60"] = (lv - lv.rolling(60).mean()) / lv.rolling(60).std()
    f["cb_share_60"] = (df.cb_volume * df.cb_close).rolling(60).sum() / df.s_quote_volume.rolling(60).sum()
    # breadth: equal-weight alt perps
    alr = pd.concat([np.log(df[f"a{a[:-4]}_close"]) for a in ALTS], axis=1)
    for w in [1, 3, 10, 30, 120]:
        b = (alr - alr.shift(w)).mean(axis=1)
        f[f"brd_ret_{w}"] = b
        f[f"brd_resid_{w}"] = (ic - ic.shift(w)) - b
    br1 = alr.diff()
    f["brd_disp_10"] = (alr - alr.shift(10)).std(axis=1)
    f["brd_up_frac_10"] = ((alr - alr.shift(10)) > 0).mean(axis=1)
    f["brd_vol_60"] = br1.mean(axis=1).rolling(60).std()
    # futures metrics (already lagged 5 min in build_data_v2)
    oi = np.log(df.mt_sum_open_interest)
    for w in [5, 15, 60, 240]:
        f[f"oi_chg_{w}"] = oi - oi.shift(w)
    f["oi_z_1440"] = (oi - oi.rolling(1440).mean()) / oi.rolling(1440).std()
    f["oi_vs_price_60"] = f["oi_chg_60"] / ((ic - ic.shift(60)).abs() + 1e-4)
    for c in ["count_toptrader_long_short_ratio", "sum_toptrader_long_short_ratio", "count_long_short_ratio"]:
        x = np.log(df[f"mt_{c}"])
        f[f"{c}"] = x
        f[f"{c}_chg_60"] = x - x.shift(60)
    tk = np.log(df.mt_sum_taker_long_short_vol_ratio.clip(1e-3))
    f["mt_taker_lsr"] = tk
    f["mt_taker_lsr_30"] = tk.rolling(30).mean()
    return pd.DataFrame({k: v.astype("float32") for k, v in f.items()}, index=df.index)

def build_v2(raw_by_sym=None, live=False):
    """raw_by_sym: optional {symbol: merged 1m frame (build_data_v2 layout)}; live=True keeps rows with unknown labels."""
    singles = {}
    for s in SYMS:
        raw = raw_by_sym.pop(s) if raw_by_sym is not None else pd.read_parquet(DATA / f"{s}_1m_v2.parquet")
        a = _single(raw); b = _extra(raw); del raw
        singles[s] = pd.concat([a, b], axis=1); del a, b; gc.collect()
        print("built", s, singles[s].shape, flush=True)
    xcols = ["ret_1", "ret_3", "ret_10", "ret_30", "basis_chg_1", "basis_chg_3", "lead_1", "taker_5", "zret_10",
             "prem_chg_1", "spot_gap", "spot_lead_1", "cb_prem_chg_1", "cb_prem_z_60", "oi_chg_15"]
    xs = {s: singles[s][xcols].add_prefix("x_") for s in SYMS}
    rets = {s: singles[s]["ret_10"] for s in SYMS}
    frames = []
    for i, s in enumerate(SYMS):
        o = SYMS[1 - i]
        f = singles.pop(s)
        f = f.join(xs[o])
        f["x_resid_10"] = f["ret_10"] - rets[o]
        f["sym"] = np.float32(i)
        ts = pd.to_datetime(f.index, unit="ms")
        mod = ts.hour * 60 + ts.minute
        f["tod_sin"] = np.sin(2 * np.pi * mod / 1440).astype("float32")
        f["tod_cos"] = np.cos(2 * np.pi * mod / 1440).astype("float32")
        f["dow"] = ts.dayofweek.astype("float32")
        f["min_in_hour"] = ts.minute.astype("float32")
        f["ts"] = ts
        f = f[(f._miss_back == 0) & ((f._miss_fwd == 0) | live) & (f.ts >= "2021-01-02")]
        num = f.select_dtypes("float32").columns
        f[num] = f[num].where(np.isfinite(f[num]))
        frames.append(f.reset_index(drop=True)); gc.collect()
    df = pd.concat(frames, ignore_index=True)
    return df

if __name__ == "__main__":
    df = build_v2()
    # dev part and holdout part saved separately so dev code never touches 2021-2022
    df[df.ts >= "2023-01-01"].reset_index(drop=True).to_parquet(DATA / "features_v2_dev.parquet")
    df[df.ts < "2023-01-01"].reset_index(drop=True).to_parquet(DATA / "features_v2_holdout.parquet")
    print(df.shape, "cols", len(df.columns))
