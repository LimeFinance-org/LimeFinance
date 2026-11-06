"""Point-in-time tradable universe (PLAN.md section 4, layer A).

The universe for UTC day D is computed only from daily bars that closed before
D 00:00 UTC, so it can be used for every decision taken during day D.

Rules (config.py):
  * crypto USDT perpetuals only (stock/commodity/index/pre-market excluded)
  * listed >= MIN_LISTING_DAYS before D (first daily bar, or the Binance Vision
    listing month for contracts older than the daily data)
  * a bar on each of the 3 days before D (data complete, still trading)
  * 7-day average quote volume >= MIN_AVG_QUOTE_VOLUME_7D, top MAX_UNIVERSE_SIZE
"""
from __future__ import annotations

from pathlib import Path

import polars as pl

from perp import config
from perp.data.exchange_rules import non_crypto_symbols

DAY_MS = 86_400_000


def load_daily(parquet_dir: Path | None = None) -> pl.DataFrame:
    """All daily klines as (symbol, day_ms, quote_volume, close)."""
    base = (parquet_dir or config.PARQUET_DIR)
    frames = []
    for d in ("monthly", "daily", "patch"):   # patch: days missing from Binance Vision
        g = base / d / "klines"
        if g.exists() and next(g.glob("*/1d/*.parquet"), None) is not None:
            frames.append(pl.scan_parquet(str(g / "*" / "1d" / "*.parquet"), include_file_paths="path"))
    lf = pl.concat(frames, how="diagonal")
    return (lf.with_columns(pl.col("path").str.extract(r"klines/([^/]+)/1d/").alias("symbol"))
              .select("symbol", pl.col("open_time").alias("day_ms"), "quote_volume", "close")
              .unique(["symbol", "day_ms"], keep="last")
              .collect()
              .sort("symbol", "day_ms"))


def is_excluded_base(symbol: str) -> bool:
    base = symbol.removesuffix("USDT")
    return base in config.EXCLUDED_BASES


def build_universe(daily: pl.DataFrame, excluded: set[str] | None = None,
                   min_listing_days: int = config.MIN_LISTING_DAYS,
                   min_qv: float = config.MIN_AVG_QUOTE_VOLUME_7D,
                   max_size: int = config.MAX_UNIVERSE_SIZE,
                   listing: pl.DataFrame | None = None) -> pl.DataFrame:
    """Return rows (day_ms, symbol, qv7, age_days, rank) for every eligible symbol-day.

    day_ms is the day the universe applies to; all inputs are from earlier days.
    """
    excluded = non_crypto_symbols() if excluded is None else excluded
    d = daily.filter(~pl.col("symbol").is_in(list(excluded)))
    d = d.filter(~pl.col("symbol").map_elements(is_excluded_base, return_dtype=pl.Boolean))
    first = d.group_by("symbol").agg(pl.col("day_ms").min().alias("first_ms"))
    # Daily data starts at DATA_START, so for older contracts the first bar is not the
    # listing date. Use the Binance Vision listing month for those (past information).
    if listing is None:
        lp = config.DATA_DIR / "listing_dates.parquet"
        listing = pl.read_parquet(lp) if lp.exists() else None
    if listing is not None:
        lst = listing.select("symbol", pl.col("listing_date").cast(pl.Datetime("ms")).dt.epoch("ms").alias("list_ms"))
        data_start = d["day_ms"].min()
        first = (first.join(lst, on="symbol", how="left")
                      .with_columns(first_ms=pl.when((pl.col("first_ms") <= data_start) & pl.col("list_ms").is_not_null())
                                    .then(pl.min_horizontal("first_ms", "list_ms")).otherwise(pl.col("first_ms")))
                      .drop("list_ms"))
    # dense calendar per symbol so rolling windows are in days, not rows
    days = pl.DataFrame({"day_ms": pl.int_range(d["day_ms"].min(), d["day_ms"].max() + 2 * DAY_MS,
                                                 DAY_MS, eager=True)})
    grid = first.join(days, how="cross").filter(pl.col("day_ms") >= pl.max_horizontal("first_ms", pl.lit(data_start if listing is not None else 0)))
    g = (grid.join(d.select("symbol", "day_ms", "quote_volume"), on=["symbol", "day_ms"], how="left")
             .sort("symbol", "day_ms")
             .with_columns(has_bar=pl.col("quote_volume").is_not_null().cast(pl.Int32),
                           qv=pl.col("quote_volume").fill_null(0.0)))
    # shift(1): the value for day D is computed from days < D
    g = g.with_columns(
        qv7=pl.col("qv").rolling_mean(7).shift(1).over("symbol"),
        bars3=pl.col("has_bar").rolling_sum(3).shift(1).over("symbol"),
        age_days=((pl.col("day_ms") - pl.col("first_ms")) // DAY_MS),
    )
    elig = g.filter((pl.col("age_days") >= min_listing_days) & (pl.col("bars3") == 3) & (pl.col("qv7") >= min_qv))
    elig = elig.with_columns(rank=pl.col("qv7").rank("ordinal", descending=True).over("day_ms"))
    return (elig.filter(pl.col("rank") <= max_size)
                .select("day_ms", "symbol", "qv7", "age_days", "rank")
                .sort("day_ms", "rank"))
