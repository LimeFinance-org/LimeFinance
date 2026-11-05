"""V2 raw merge, 2021-01-01..2026-11-04: index / perp / premium / spot (as V1) + Coinbase spot + alt perps + futures metrics."""
import glob, io, zipfile
from pathlib import Path
import numpy as np, pandas as pd
from build_data import load, ROOT

ALTS = ["SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT"]
CB = {"BTCUSDT": "BTC-USD", "ETHUSDT": "ETH-USD"}
METRIC_LAG_MIN = 5  # a 5-min metrics row stamped T is used only from minute T+5 onward

def metrics(sym):
    fr = []
    for f in sorted(glob.glob(str(ROOT / "raw" / "metrics" / sym / "*.zip"))):
        with zipfile.ZipFile(f) as z:
            fr.append(pd.read_csv(io.BytesIO(z.read(z.namelist()[0]))))
    m = pd.concat(fr)
    m["t"] = pd.to_datetime(m.create_time).dt.as_unit("ms").astype("int64") + METRIC_LAG_MIN * 60000
    m = m.drop(columns=["create_time", "symbol"]).drop_duplicates("t").set_index("t").sort_index()
    return m.add_prefix("mt_").astype("float64")

if __name__ == "__main__":
    alt = {a: load("klines", a)[["close", "quote_volume"]].add_prefix(f"a{a[:-4]}_") for a in ALTS}
    for sym in ["BTCUSDT", "ETHUSDT"]:
        idx = load("indexPriceKlines", sym)[["open", "high", "low", "close"]].add_prefix("i_")
        prp = load("klines", sym)[["open", "high", "low", "close", "volume", "quote_volume", "count", "taker_buy_volume"]].add_prefix("p_")
        prem = load("premiumIndexKlines", sym)[["open", "high", "low", "close"]].add_prefix("m_")
        spot = load("spot", sym)[["open", "high", "low", "close", "volume", "quote_volume", "count", "taker_buy_volume"]].add_prefix("s_")
        df = idx.join(prp, how="outer").join(prem, how="outer").join(spot, how="outer")
        full = pd.RangeIndex(int(df.index.min()), int(df.index.max()) + 60000, 60000)
        df = df.reindex(full)
        for a in ALTS:
            df = df.join(alt[a])
        cb = pd.read_parquet(ROOT / "raw" / "coinbase" / f"{CB[sym]}.parquet")
        cb = cb.set_index(cb.time.astype("int64") * 1000)[["close", "volume"]].add_prefix("cb_")
        df = df.join(cb)
        df["cb_volume"] = df.cb_volume.fillna(0)
        df["cb_close"] = df.cb_close.ffill(limit=5)
        mt = metrics(sym)
        df = df.join(mt.reindex(df.index, method="ffill", tolerance=15 * 60000))
        df = df.astype("float64"); df.index.name = "open_time"
        print(sym, len(df), pd.to_datetime(df.index.min(), unit="ms"), pd.to_datetime(df.index.max(), unit="ms"),
              {c: int(df[c].isna().sum()) for c in ["i_close", "p_close", "m_close", "s_close", "cb_close", "aSOL_close", "mt_sum_open_interest"]}, flush=True)
        df.to_parquet(ROOT / f"{sym}_1m_v2.parquet")
