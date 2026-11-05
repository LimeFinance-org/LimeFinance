"""V4 fresh-test features: V1 features for SOL/BNB/XRP/DOGE index 10m direction, partner asset = BTC, sym = 1.
Mirrors features.build exactly. Rows 2023-01-02 .. 2026-11-04 -> data/features_alts_<SYM>.parquet (one file per asset to limit memory)."""
import gc
import numpy as np, pandas as pd
from features import _single, DATA
from build_data import load

ALTS = ["SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT"]
XC = ["ret_1", "ret_3", "ret_10", "ret_30", "basis_chg_1", "basis_chg_3", "lead_1", "taker_5", "zret_10", "prem_chg_1", "spot_gap", "spot_lead_1"]


def raw_alt(sym):
    idx = load("indexPriceKlines", sym)[["open", "high", "low", "close"]].add_prefix("i_")
    prp = load("klines", sym)[["open", "high", "low", "close", "volume", "quote_volume", "count", "taker_buy_volume"]].add_prefix("p_")
    prem = load("premiumIndexKlines", sym)[["open", "high", "low", "close"]].add_prefix("m_")
    spot = load("spot", sym)[["open", "high", "low", "close", "volume", "quote_volume", "count", "taker_buy_volume"]].add_prefix("s_")
    df = idx.join(prp, how="outer").join(prem, how="outer").join(spot, how="outer").astype("float64")
    df = df[df.index >= int(pd.Timestamp("2022-12-01").value // 10**6)]
    return df.reindex(pd.RangeIndex(int(df.index.min()), int(df.index.max()) + 60000, 60000))


if __name__ == "__main__":
    btc = pd.read_parquet(DATA / "BTCUSDT_1m.parquet")
    btc = btc[btc.index >= int(pd.Timestamp("2022-12-01").value // 10**6)]
    fb = _single(btc); del btc
    out = []
    for i, a in enumerate(ALTS):
        r = raw_alt(a)
        f = _single(r); del r
        o = fb.reindex(f.index)
        for c in XC:
            f[f"x_{c}"] = o[c]
        f["x_resid_10"] = f["ret_10"] - o["ret_10"]
        f["sym"] = 1
        ts = pd.to_datetime(f.index, unit="ms"); mod = ts.hour * 60 + ts.minute
        f["tod_sin"] = np.sin(2 * np.pi * mod / 1440); f["tod_cos"] = np.cos(2 * np.pi * mod / 1440)
        f["dow"] = ts.dayofweek; f["min_in_hour"] = ts.minute; f["ts"] = ts; f["asset"] = i
        miss_btc = fb["_miss_back"].reindex(f.index).fillna(1).values
        f = f[(f._miss_back == 0) & (f._miss_fwd == 0) & (miss_btc == 0) & (f.ts >= "2023-01-02")]
        num = f.select_dtypes("float32").columns
        f[num] = f[num].where(np.isfinite(f[num]))
        f.reset_index(drop=True).to_parquet(DATA / f"features_alts_{a}.parquet"); print(a, len(f), flush=True)
        del f; gc.collect()
