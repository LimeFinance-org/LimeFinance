"""Fill gaps in Binance Vision minute archives with official data.

Binance Vision occasionally lacks whole days (e.g. 2026-10-28 for every symbol,
mark price for 2026-06-29 and 2026-10-29). For each gap found in the planned
symbol-months we try, in order:
  1. the Vision *daily* archive for that day (checksum verified)
  2. the official REST endpoint (/fapi/v1/klines or /fapi/v1/markPriceKlines,
     served via www.binance.com because fapi.binance.com returns HTTP 451 here)
Fills are written to parquet/patch/<dataset>/<SYM>/1m/ and listed in
data/manifests/gapfill.json with their source. Minutes the exchange itself has
no bar for (trading halts) stay missing; the engine does not trade through them.

    python -m perp.data.gapfill
"""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import numpy as np
import polars as pl
import requests

from perp.config import DATA_DIR, PARQUET_DIR
from perp.data import vision
from perp.data.fetch import KLINE_COLS, parse
from perp.data.qa import _month_bounds, _scan

MIN_MS = 60_000
DAY_MS = 86_400_000
API = {"klines": "https://www.binance.com/fapi/v1/klines",
       "markPriceKlines": "https://www.binance.com/fapi/v1/markPriceKlines"}
KEEP = {"klines": ["open_time", "open", "high", "low", "close", "quote_volume", "count", "taker_buy_quote_volume"],
        "markPriceKlines": ["open_time", "open", "high", "low", "close"]}


def patch_dir(dataset: str, sym: str):
    return PARQUET_DIR / "patch" / dataset / sym / "1m"


def missing_ranges(dataset: str, sym: str, m) -> list[tuple[int, int]]:
    """[start, end) ranges inside the month not covered by archive + existing patches."""
    lo, hi = _month_bounds(m)
    parts = []
    df = _scan(dataset, sym, m)
    if df is not None:
        parts.append(df["open_time"].to_numpy())
    for p in sorted(patch_dir(dataset, sym).glob(f"*{m.year:04d}-{m.month:02d}-*.parquet")):
        parts.append(pl.read_parquet(p, columns=["open_time"])["open_time"].to_numpy())
    if not parts:
        return []
    have = np.unique(np.concatenate(parts))
    first = int(have.min())
    if dataset == "markPriceKlines":   # mark must cover everything the trade bars cover
        k = _scan("klines", sym, m)
        if k is not None:
            first = min(first, int(k["open_time"].min()))
    end = min(hi, int(datetime.now(timezone.utc).timestamp() * 1000) // DAY_MS * DAY_MS)
    grid = np.arange(max(lo, first), end, MIN_MS, dtype=np.int64)
    miss = grid[~np.isin(grid, have)]
    if not len(miss):
        return []
    breaks = np.where(np.diff(miss) != MIN_MS)[0]
    starts = np.r_[miss[0], miss[breaks + 1]]
    ends = np.r_[miss[breaks], miss[-1]] + MIN_MS
    return [(int(a), int(b)) for a, b in zip(starts, ends)]


def _from_vision_daily(dataset: str, sym: str, day_ms: int) -> pl.DataFrame | None:
    day = datetime.fromtimestamp(day_ms / 1000, timezone.utc).strftime("%Y-%m-%d")
    f = vision.RemoteFile(f"{vision.UM}/daily/{dataset}/{sym}/1m/{sym}-1m-{day}.zip")
    try:
        path, _ = vision.download(f)
    except Exception:  # noqa: BLE001 - 404 or bad archive -> fall back to API
        return None
    try:
        return parse(dataset, path, prune=True)
    finally:
        path.unlink(missing_ok=True)


def _from_api(dataset: str, sym: str, start: int, end: int) -> pl.DataFrame | None:
    rows = []
    t = start
    while t < end:
        for attempt in range(5):
            r = requests.get(API[dataset], params={"symbol": sym, "interval": "1m", "startTime": t,
                                                   "endTime": end - 1, "limit": 1500}, timeout=30)
            if r.status_code == 200:
                break
            time.sleep(2 ** attempt)
        r.raise_for_status()
        batch = r.json()
        if not batch:
            break
        rows += batch
        t = batch[-1][0] + MIN_MS
        time.sleep(0.1)
    if not rows:
        return None
    df = pl.DataFrame(rows, schema=KLINE_COLS, orient="row")
    df = df.with_columns(pl.col("open_time").cast(pl.Int64),
                         *[pl.col(c).cast(pl.Float64) for c in ("open", "high", "low", "close", "quote_volume",
                                                                 "taker_buy_quote_volume")],
                         pl.col("count").cast(pl.Int64))
    return df.select(KEEP[dataset]).filter((pl.col("open_time") >= start) & (pl.col("open_time") < end))


def fill(dataset: str, sym: str, m) -> list[dict]:
    log = []
    for a, b in missing_ranges(dataset, sym, m):
        parts = []
        # whole missing days: try the Vision daily archive first
        d = a // DAY_MS * DAY_MS
        while d < b:
            if d >= a and d + DAY_MS <= b:
                v = _from_vision_daily(dataset, sym, d)
                if v is not None and len(v):
                    parts.append(("vision_daily", v.select(KEEP[dataset])))
            d += DAY_MS
        covered = set()
        for _, p in parts:
            covered |= set(p["open_time"].to_list())
        rest = [t for t in range(a, b, MIN_MS) if t not in covered]
        if rest:
            api = _from_api(dataset, sym, rest[0], rest[-1] + MIN_MS)
            if api is not None:
                api = api.filter(~pl.col("open_time").is_in(list(covered)))
                if len(api):
                    parts.append(("api", api))
        for src, p in parts:
            out = patch_dir(dataset, sym) / f"{sym}-1m-{m.year:04d}-{m.month:02d}-{a}-{src}.parquet"
            out.parent.mkdir(parents=True, exist_ok=True)
            p.write_parquet(out, compression="zstd")
            log.append({"dataset": dataset, "symbol": sym, "range": [a, b], "source": src, "rows": p.height})
        if not parts:
            log.append({"dataset": dataset, "symbol": sym, "range": [a, b], "source": "none", "rows": 0})
    return log


def main() -> int:
    plan = pl.read_parquet(DATA_DIR / "minute_plan.parquet")
    jobs = [(ds, s, m) for ds in ("klines", "markPriceKlines")
            for s, m in zip(plan["symbol"].to_list(), plan["m"].to_list())]
    with ThreadPoolExecutor(6) as ex:
        logs = [x for part in ex.map(lambda j: fill(*j), jobs) for x in part]
    path = DATA_DIR / "manifests" / "gapfill.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"updated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                "fills": logs}, indent=1))
    df = pl.DataFrame(logs) if logs else pl.DataFrame()
    if len(df):
        print(df.group_by("dataset", "source").agg(pl.len().alias("gaps"), pl.col("rows").sum()).sort("dataset", "source"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


def fill_daily(symbols: list[str], day: str) -> int:
    """Fill one missing UTC day of 1d klines from the official endpoint (Binance Vision
    lacks e.g. 2026-10-28 for every symbol). Writes parquet/patch/klines/<SYM>/1d/."""
    from perp.data.fetch import KLINE_SCHEMA
    t0 = int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp() * 1000)
    n = 0
    for sym in symbols:
        out = PARQUET_DIR / "patch" / "klines" / sym / "1d" / f"{sym}-1d-{day}-api.parquet"
        if out.exists():
            continue
        r = requests.get(API["klines"], params={"symbol": sym, "interval": "1d", "startTime": t0,
                                                "endTime": t0 + DAY_MS - 1, "limit": 2}, timeout=30)
        if r.status_code != 200 or not r.json():
            continue
        df = pl.DataFrame(r.json(), schema=KLINE_COLS, orient="row").drop("ignore")
        df = df.with_columns([pl.col(c).cast(t) for c, t in KLINE_SCHEMA.items()]).filter(pl.col("open_time") == t0)
        if len(df):
            out.parent.mkdir(parents=True, exist_ok=True)
            df.write_parquet(out)
            n += 1
        time.sleep(0.05)
    return n
