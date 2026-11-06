"""Aggregate local 1m bars (archives + patches) into 1h bars per symbol.

An hour's bar is labelled by its open time and only exists once all its minutes
are in the past, so it can be used at the hour's close. `n_min` records how many
minutes were present (hours with gaps can be filtered).

    python -m perp.data.resample
"""
from __future__ import annotations

import multiprocessing as mp
from concurrent.futures import ProcessPoolExecutor

import polars as pl

from perp.config import DATA_DIR, PARQUET_DIR

OUT = PARQUET_DIR / "derived" / "1h"


def one(sym: str) -> tuple[str, int]:
    files = sorted((PARQUET_DIR / "monthly" / "klines" / sym / "1m").glob("*.parquet")) + \
        sorted((PARQUET_DIR / "daily" / "klines" / sym / "1m").glob("*.parquet")) + \
        sorted((PARQUET_DIR / "patch" / "klines" / sym / "1m").glob("*.parquet"))
    if not files:
        return sym, 0
    cols = ["open_time", "open", "high", "low", "close", "quote_volume", "taker_buy_quote_volume", "count"]
    df = (pl.concat([pl.read_parquet(f, columns=cols) for f in files], how="vertical_relaxed")
            .unique("open_time", keep="first").sort("open_time"))
    h = (df.with_columns(hour=(pl.col("open_time") // 3_600_000) * 3_600_000)
           .group_by("hour", maintain_order=True)
           .agg(pl.col("open").first(), pl.col("high").max(), pl.col("low").min(), pl.col("close").last(),
                pl.col("quote_volume").sum(), pl.col("taker_buy_quote_volume").sum(), pl.col("count").sum(),
                pl.len().alias("n_min"))
           .rename({"hour": "open_time"}))
    OUT.mkdir(parents=True, exist_ok=True)
    h.write_parquet(OUT / f"{sym}.parquet")
    return sym, h.height


def main():
    syms = sorted(pl.read_parquet(DATA_DIR / "minute_plan.parquet")["symbol"].unique().to_list())
    with ProcessPoolExecutor(2, mp_context=mp.get_context("spawn")) as ex:   # polars + fork can deadlock
        n = sum(r[1] for r in ex.map(one, syms))
    print("symbols", len(syms), "hour bars", n)


if __name__ == "__main__":
    main()
