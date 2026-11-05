"""Causal feature construction. Every feature at row t uses only data up to the close of minute t."""
from pathlib import Path
import numpy as np
import pandas as pd

DATA = Path(__file__).resolve().parent / "data"
SYMS = ["BTCUSDT", "ETHUSDT"]
H = 10  # horizon in minutes


def _single(df: pd.DataFrame) -> pd.DataFrame:
    f = {}
    ic, pc = np.log(df.i_close), np.log(df.p_close)
    r1 = ic.diff()
    pr1 = pc.diff()
    for w in [1, 2, 3, 5, 10, 15, 30, 60, 120, 240, 720]:
        f[f"ret_{w}"] = ic - ic.shift(w)
    for w in [1, 3, 10, 30]:
        f[f"pret_{w}"] = pc - pc.shift(w)
    for w in [10, 30, 60, 240, 1440]:
        f[f"vol_{w}"] = r1.rolling(w).std()
    f["vol_ratio_10_240"] = f["vol_10"] / f["vol_240"]
    for w in [5, 10, 30, 60]:
        f[f"zret_{w}"] = f[f"ret_{w}" if w != 5 else "ret_5"] / (f["vol_240"] * np.sqrt(w))
    # basis between perp last price and index (perp usually leads)
    basis = pc - ic
    f["basis"] = basis
    for w in [1, 3, 10]:
        f[f"basis_chg_{w}"] = basis - basis.shift(w)
    for w in [60, 1440]:
        m, s = basis.rolling(w).mean(), basis.rolling(w).std()
        f[f"basis_z_{w}"] = (basis - m) / s
    f["lead_1"] = pr1 - r1
    # intraminute shape of index bar
    rng = np.log(df.i_high) - np.log(df.i_low)
    f["i_range"] = rng
    f["i_clv"] = (df.i_close - df.i_low) / (df.i_high - df.i_low).replace(0, np.nan)
    f["p_clv"] = (df.p_close - df.p_low) / (df.p_high - df.p_low).replace(0, np.nan)
    for w in [30, 60, 240, 1440]:
        hi = np.log(df.i_high).rolling(w).max()
        lo = np.log(df.i_low).rolling(w).min()
        f[f"pos_{w}"] = (ic - lo) / (hi - lo)
    for span in [10, 30, 120, 480]:
        f[f"ema_dist_{span}"] = ic - ic.ewm(span=span, adjust=False).mean()
    # order flow
    tb = df.p_taker_buy_volume / df.p_volume.replace(0, np.nan)
    f["taker_1"] = tb
    for w in [5, 15, 60]:
        f[f"taker_{w}"] = df.p_taker_buy_volume.rolling(w).sum() / df.p_volume.rolling(w).sum()
    lv = np.log1p(df.p_quote_volume)
    f["vol_z_60"] = (lv - lv.rolling(60).mean()) / lv.rolling(60).std()
    f["vol_z_1440"] = (lv - lv.rolling(1440).mean()) / lv.rolling(1440).std()
    lc = np.log1p(df.p_count)
    f["cnt_z_60"] = (lc - lc.rolling(60).mean()) / lc.rolling(60).std()
    f["signed_flow_10"] = ((2 * tb - 1) * df.p_quote_volume).rolling(10).sum() / df.p_quote_volume.rolling(1440).mean()
    # run length of same-direction minutes
    sgn = np.sign(r1).fillna(0)
    grp = (sgn != sgn.shift()).cumsum()
    f["run_len"] = sgn.groupby(grp).cumcount().add(1) * sgn
    # premium index (built from order-book impact bid/ask, sampled every 5s)
    pm = df.m_close
    f["prem"] = pm
    f["prem_minus_basis"] = pm - basis
    for w in [1, 3, 10]:
        f[f"prem_chg_{w}"] = pm - pm.shift(w)
    f["prem_z_60"] = (pm - pm.rolling(60).mean()) / pm.rolling(60).std()
    f["prem_z_1440"] = (pm - pm.rolling(1440).mean()) / pm.rolling(1440).std()
    f["prem_range"] = df.m_high - df.m_low
    f["prem_clv"] = (df.m_close - df.m_low) / (df.m_high - df.m_low).replace(0, np.nan)
    # Binance spot (an index constituent)
    sc = np.log(df.s_close)
    f["spot_gap"] = sc - ic
    f["spot_gap_z_60"] = (f["spot_gap"] - f["spot_gap"].rolling(60).mean()) / f["spot_gap"].rolling(60).std()
    f["spot_gap_chg_1"] = f["spot_gap"].diff()
    f["spot_lead_1"] = sc.diff() - r1
    for w in [3, 10]:
        f[f"sret_{w}"] = sc - sc.shift(w)
    stb = df.s_taker_buy_volume / df.s_volume.replace(0, np.nan)
    f["s_taker_1"] = stb
    for w in [5, 15, 60]:
        f[f"s_taker_{w}"] = df.s_taker_buy_volume.rolling(w).sum() / df.s_volume.rolling(w).sum()
    f["s_clv"] = (df.s_close - df.s_low) / (df.s_high - df.s_low).replace(0, np.nan)
    lsv = np.log1p(df.s_quote_volume)
    f["s_vol_z_60"] = (lsv - lsv.rolling(60).mean()) / lsv.rolling(60).std()
    f["spot_perp_volratio"] = np.log1p(df.s_quote_volume.rolling(15).sum()) - np.log1p(df.p_quote_volume.rolling(15).sum())
    out = pd.DataFrame({k: v.astype("float32") for k, v in f.items()}, index=df.index)
    del f
    # gap guard: any missing minute in last 1440 (features) or next H+1 (labels)
    miss = (df.i_close.isna() | df.p_close.isna()).astype(int)
    out["_miss_back"] = miss.rolling(1440, min_periods=1).sum()
    out["_miss_fwd"] = miss[::-1].rolling(17, min_periods=1).sum()[::-1]
    # labels: settle vs entry; ties count as loss for either direction
    c = df.i_close
    out["_ret_fwd"] = np.log(c.shift(-H)) - np.log(c)
    for h in [5, 15]:
        out[f"_ret_fwd_{h}"] = np.log(c.shift(-h)) - np.log(c)
    out["_ret_fwd_delay"] = np.log(c.shift(-H - 1)) - np.log(c.shift(-1))
    return out


def build(raw=None, live=False) -> pd.DataFrame:
    """raw: optional {symbol: 1m frame indexed by open_time ms}. live=True keeps rows whose future label is unknown.

    Row `ts` is the OPEN time of minute t; features are known at its close (ts + 1 minute), which is the decision time.
    """
    if raw is None:
        raw = {s: pd.read_parquet(DATA / f"{s}_1m.parquet") for s in SYMS}
    feats = {s: _single(raw.pop(s)) for s in SYMS}
    frames = []
    for i, s in enumerate(SYMS):
        o = SYMS[1 - i]
        f = feats[s].copy()
        for c in ["ret_1", "ret_3", "ret_10", "ret_30", "basis_chg_1", "basis_chg_3", "lead_1", "taker_5", "zret_10", "prem_chg_1", "spot_gap", "spot_lead_1"]:
            f[f"x_{c}"] = feats[o][c]
        f["x_resid_10"] = f["ret_10"] - feats[o]["ret_10"]
        f["sym"] = i
        frames.append(f)
    df = pd.concat(frames)
    ts = pd.to_datetime(df.index, unit="ms")
    mod = ts.hour * 60 + ts.minute
    df["tod_sin"] = np.sin(2 * np.pi * mod / 1440)
    df["tod_cos"] = np.cos(2 * np.pi * mod / 1440)
    df["dow"] = ts.dayofweek
    df["min_in_hour"] = ts.minute
    df["ts"] = ts
    del frames, feats
    df = df[(df._miss_back == 0) & ((df._miss_fwd == 0) | live)]
    num = df.select_dtypes("float32").columns
    df[num] = df[num].where(np.isfinite(df[num]))
    return df.reset_index(drop=True)


FEATURES_EXCLUDE = {"ts", "_miss_back", "_miss_fwd", "_ret_fwd", "_ret_fwd_delay", "_ret_fwd_5", "_ret_fwd_15"}


if __name__ == "__main__":
    df = build()
    df.to_parquet(DATA / "features.parquet")
    print(df.shape, df.ts.min(), df.ts.max())
    print("up rate", (df._ret_fwd > 0).mean(), "tie rate", (df._ret_fwd == 0).mean())
