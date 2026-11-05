"""Merge Binance data.binance.vision 1m zips (index price + USDT-M perp) into one parquet per symbol."""
import glob, io, zipfile, sys
from pathlib import Path
import pandas as pd

ROOT = Path(__file__).resolve().parent / "data"
COLS = ["open_time","open","high","low","close","volume","close_time","quote_volume",
        "count","taker_buy_volume","taker_buy_quote_volume","ignore"]

def load(kind, sym):
    frames = []
    for f in sorted(glob.glob(str(ROOT / "raw" / kind / sym / "*.zip"))):
        with zipfile.ZipFile(f) as z:
            raw = z.read(z.namelist()[0])
        first = raw[:20].decode()
        df = pd.read_csv(io.BytesIO(raw), header=0 if first.startswith("open_time") else None, names=COLS)
        frames.append(df)
    df = pd.concat(frames).drop_duplicates("open_time").sort_values("open_time")
    df["open_time"] = df["open_time"].astype("int64")
    # some files use microseconds
    df.loc[df.open_time > 1e14, "open_time"] //= 1000
    return df.set_index("open_time")

def main():
  for sym in ["BTCUSDT", "ETHUSDT"]:
      idx = load("indexPriceKlines", sym)[["open","high","low","close"]].add_prefix("i_")
      prp = load("klines", sym)[["open","high","low","close","volume","quote_volume","count","taker_buy_volume"]].add_prefix("p_")
      prem = load("premiumIndexKlines", sym)[["open","high","low","close"]].add_prefix("m_")
      spot = load("spot", sym)[["open","high","low","close","volume","quote_volume","count","taker_buy_volume"]].add_prefix("s_")
      df = idx.join(prp, how="outer").join(prem, how="outer").join(spot, how="outer").astype("float64")
      full = pd.RangeIndex(int(df.index.min()), int(df.index.max()) + 60000, 60000)
      gaps = len(full) - len(df)
      df = df.reindex(full)
      df.index.name = "open_time"
      print(sym, len(df), "rows", pd.to_datetime(df.index.min(), unit="ms"), "->",
            pd.to_datetime(df.index.max(), unit="ms"), "missing minutes:", gaps,
            "index NaN:", int(df.i_close.isna().sum()), "perp NaN:", int(df.p_close.isna().sum()),
            "prem NaN:", int(df.m_close.isna().sum()), "spot NaN:", int(df.s_close.isna().sum()))
      df.to_parquet(ROOT / f"{sym}_1m.parquet")


if __name__ == "__main__":
    main()
