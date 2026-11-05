"""Fetch Coinbase Exchange 1m candles (BTC-USD, ETH-USD) 2021-01-01..2026-11-05 into data/raw/coinbase/<product>.parquet."""
import time, sys, concurrent.futures as cf
from pathlib import Path
import pandas as pd, requests

OUT = Path(__file__).resolve().parent / "data" / "raw" / "coinbase"; OUT.mkdir(parents=True, exist_ok=True)
URL = "https://api.exchange.coinbase.com/products/{}/candles"
S = requests.Session(); S.headers["User-Agent"] = "research-client"

def chunk(product, start):
    end = start + pd.Timedelta(minutes=300)
    for i in range(8):
        try:
            r = S.get(URL.format(product), params={"granularity": 60, "start": start.isoformat(), "end": end.isoformat()}, timeout=20)
            if r.status_code == 429:
                time.sleep(1 + i); continue
            r.raise_for_status(); return r.json()
        except Exception:
            time.sleep(2 ** i)
    print("FAIL", product, start, flush=True); return []

START = sys.argv[1] if len(sys.argv) > 1 else "2021-01-01"
END = sys.argv[2] if len(sys.argv) > 2 else "2026-11-05"
SUFFIX = sys.argv[3] if len(sys.argv) > 3 else ""
for product in ["BTC-USD", "ETH-USD"]:
    f = OUT / f"{product}{SUFFIX}.parquet"
    if f.exists(): continue
    starts = list(pd.date_range(START, END, freq="300min", tz="UTC"))
    rows = []
    with cf.ThreadPoolExecutor(24) as ex:
        for k, res in enumerate(ex.map(lambda s: chunk(product, s), starts)):
            rows.extend(res)
            if k % 1000 == 0: print(product, k, len(starts), flush=True)
    df = pd.DataFrame(rows, columns=["time", "low", "high", "open", "close", "volume"]).drop_duplicates("time").sort_values("time")
    df.to_parquet(f); print("saved", product, len(df), flush=True)
