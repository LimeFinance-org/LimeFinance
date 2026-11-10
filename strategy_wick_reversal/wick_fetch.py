"""下载 EXTRA_SYMBOLS 的 1m K 线与资金费率（data.binance.vision，SHA256 校验），多币种并行。"""
from __future__ import annotations

import hashlib
import json
import sys
from concurrent.futures import ThreadPoolExecutor

import pandas as pd

import wick_config as W

sys.path.insert(0, str(W.FAST_DIR))
from fetch_data import BASE, KLINE_COLS, fetch_zip, months, read_zip_csv  # noqa: E402


def one(symbol: str) -> dict:
    cache = W.DATA_DIR / "raw" / symbol
    cache.mkdir(parents=True, exist_ok=True)
    kl, fr, miss = [], [], []
    for m in months(W.DATA_START, W.DATA_END):
        b = fetch_zip(f"{BASE}/klines/{symbol}/1m/{symbol}-1m-{m}.zip", cache)
        (kl.append(read_zip_csv(b, KLINE_COLS)) if b is not None else miss.append(m))
        fb = fetch_zip(f"{BASE}/fundingRate/{symbol}/{symbol}-fundingRate-{m}.zip", cache)
        if fb is not None:
            fr.append(read_zip_csv(fb, None))
    df = pd.concat(kl, ignore_index=True).drop(columns=["ignore"]).astype({"open_time": "int64"})
    df = df.drop_duplicates("open_time").sort_values("open_time").reset_index(drop=True)
    for c in ("open", "high", "low", "close", "volume", "quote_volume", "taker_buy_volume", "taker_buy_quote_volume"):
        df[c] = df[c].astype("float64")
    out = W.DATA_DIR / f"{symbol}_1m.parquet"
    df.to_parquet(out, index=False)
    f = pd.concat(fr, ignore_index=True)
    f.columns = [str(c) for c in f.columns]
    tcol = "calc_time" if "calc_time" in f.columns else f.columns[0]
    rcol = "last_funding_rate" if "last_funding_rate" in f.columns else f.columns[-1]
    f = f[[tcol, rcol]].rename(columns={tcol: "time", rcol: "rate"}).drop_duplicates("time").sort_values("time")
    f.to_csv(W.DATA_DIR / f"{symbol}_funding.csv", index=False)
    gaps = int((df.open_time.diff().dropna() != W.BAR_MS).sum())
    info = {"rows": len(df), "first": str(pd.to_datetime(int(df.open_time.iloc[0]), unit="ms")),
            "last": str(pd.to_datetime(int(df.open_time.iloc[-1]), unit="ms")), "gaps": gaps,
            "missing_months": miss, "sha256": hashlib.sha256(out.read_bytes()).hexdigest(), "funding_rows": len(f)}
    print(symbol, {k: v for k, v in info.items() if k != "sha256"}, flush=True)
    return info


def main():
    W.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(4) as ex:
        res = dict(zip(W.EXTRA_SYMBOLS, ex.map(one, W.EXTRA_SYMBOLS)))
    (W.DATA_DIR / "manifest.json").write_text(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
