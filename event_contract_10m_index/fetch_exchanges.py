"""Fetch Bitstamp (USD) and OKX (USDT) spot 1m candles 2021-01-01..2026-11-05 -> data/raw/<ex>/<pair>.parquet."""
import time, sys, threading, concurrent.futures as cf
from pathlib import Path
import pandas as pd, requests

OUT = Path(__file__).resolve().parent / "data" / "raw"
S = requests.Session(); S.headers["User-Agent"] = "research-client"
T0, T1 = int(pd.Timestamp("2021-01-01", tz="UTC").timestamp()), int(pd.Timestamp("2026-11-05", tz="UTC").timestamp())
lock = threading.Lock(); last = [0.0]

def throttle(min_gap):
    with lock:
        wait = last[0] + min_gap - time.time()
        if wait > 0: time.sleep(wait)
        last[0] = time.time()

def get(url, params, gap):
    for i in range(8):
        throttle(gap)
        try:
            r = S.get(url, params=params, timeout=30)
            if r.status_code == 429: time.sleep(2 + i); continue
            r.raise_for_status(); return r.json()
        except Exception:
            time.sleep(2 ** min(i, 5))
    print("FAIL", url, params, flush=True); return None

def bitstamp(pair):
    def one(s):
        j = get(f"https://www.bitstamp.net/api/v2/ohlc/{pair}/", {"step": 60, "limit": 1000, "start": s}, 0.12)
        return [] if not j else [(int(x["timestamp"]), float(x["close"]), float(x["volume"])) for x in j["data"]["ohlc"]]
    return list(range(T0, T1, 60000)), one

def okx(inst):
    def one(s):  # 'after' returns candles strictly older than the given ts (ms)
        j = get("https://www.okx.com/api/v5/market/history-candles", {"instId": inst, "bar": "1m", "limit": 100, "after": (s + 6000) * 1000}, 0.11)
        return [] if not j or j.get("code") != "0" else [(int(x[0]) // 1000, float(x[4]), float(x[5])) for x in j["data"]]
    return list(range(T0, T1, 6000)), one

jobs = [("bitstamp", "btcusd", bitstamp), ("bitstamp", "ethusd", bitstamp), ("okx", "BTC-USDT", okx), ("okx", "ETH-USDT", okx)]
for ex, pair, fn in jobs:
    f = OUT / ex / f"{pair}.parquet"; f.parent.mkdir(parents=True, exist_ok=True)
    if f.exists(): continue
    starts, one = fn(pair)
    rows = []
    with cf.ThreadPoolExecutor(24) as pool:
        for k, res in enumerate(pool.map(one, starts)):
            rows.extend(res)
            if k % 2000 == 0: print(ex, pair, k, len(starts), flush=True)
    df = pd.DataFrame(rows, columns=["time", "close", "volume"]).drop_duplicates("time").sort_values("time")
    df.to_parquet(f); print("saved", ex, pair, len(df), flush=True)
