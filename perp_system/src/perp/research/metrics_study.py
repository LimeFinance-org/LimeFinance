"""Research iteration 7: positioning / crowding signals from Binance futures metrics.

Data: 5-minute open interest, top-trader long/short (accounts and positions),
global long/short accounts, taker buy/sell volume ratio (Binance Vision
`metrics`). Each 5-minute row is shifted +5 minutes (publication lag) and the
last available value at or before each hour's close is used for that hour.

Measure: Spearman rank IC between each feature at hour t and the cross-sectional
forward return over (t, t+h] for h = 4 and 24 hours, by month, development
years 2024 and 2025 separately.

    python -m perp.research.metrics_study
"""
from __future__ import annotations

import numpy as np
import polars as pl

from perp import config

H_MS = 3_600_000
DAY_MS = 86_400_000
DEV_FIRST, DEV_LAST = "2024-01-01", "2025-12-31"
MCOLS = ["sum_open_interest_value", "count_toptrader_long_short_ratio", "sum_toptrader_long_short_ratio",
         "count_long_short_ratio", "sum_taker_long_short_vol_ratio"]


def load_metrics_hourly(sym: str) -> pl.DataFrame | None:
    files = sorted((config.PARQUET_DIR / "daily" / "metrics" / sym).glob("*.parquet"))
    if not files:
        return None
    m = pl.concat([pl.read_parquet(f) for f in files], how="diagonal_relaxed")
    m = m.select(["time"] + [c for c in MCOLS if c in m.columns]).unique("time").sort("time")
    m = m.with_columns((pl.col("time") + 5 * 60_000).alias("avail"))           # publication lag
    # value usable at the close of hour H = last row with avail <= H + 1h
    m = m.with_columns(hour=((pl.col("avail") - 1) // H_MS) * H_MS)
    return m.group_by("hour").agg([pl.col(c).last() for c in MCOLS if c in m.columns]).sort("hour")


def panel(syms):
    member = pl.read_parquet(config.DATA_DIR / "universe.parquet").select("symbol", "day_ms")
    frames = []
    for s in syms:
        hp = config.PARQUET_DIR / "derived" / "1h" / f"{s}.parquet"
        mh = load_metrics_hourly(s)
        if mh is None or not hp.exists():
            continue
        h = pl.read_parquet(hp).select(pl.col("open_time").alias("hour"), "close", "quote_volume")
        df = h.join(mh, on="hour", how="left").sort("hour")
        df = df.with_columns(
            symbol=pl.lit(s),
            ret_1=pl.col("close").log().diff(),
            ret_24=pl.col("close").log() - pl.col("close").log().shift(24),
            fwd_4=pl.col("close").log().shift(-4) - pl.col("close").log(),
            fwd_24=pl.col("close").log().shift(-24) - pl.col("close").log(),
            oi_chg_1=pl.col("sum_open_interest_value").log().diff(),
            oi_chg_24=pl.col("sum_open_interest_value").log() - pl.col("sum_open_interest_value").log().shift(24),
            top_acct=pl.col("count_toptrader_long_short_ratio").log(),
            top_pos=pl.col("sum_toptrader_long_short_ratio").log(),
            glob_acct=pl.col("count_long_short_ratio").log(),
            taker=pl.col("sum_taker_long_short_vol_ratio").log(),
        ).with_columns(
            top_pos_chg_24=pl.col("top_pos") - pl.col("top_pos").shift(24),
            glob_acct_chg_24=pl.col("glob_acct") - pl.col("glob_acct").shift(24),
            taker_24=pl.col("taker").rolling_mean(24),
            oi_vs_price_24=pl.col("oi_chg_24") - pl.col("ret_24"),
            day_ms=(pl.col("hour") // DAY_MS) * DAY_MS,
        )
        frames.append(df)
    df = pl.concat(frames, how="diagonal_relaxed")
    df = df.join(member, on=["symbol", "day_ms"], how="inner")            # point-in-time universe
    lo = int(np.datetime64(DEV_FIRST, "ms").astype(np.int64))
    hi = int(np.datetime64(DEV_LAST, "ms").astype(np.int64)) + DAY_MS
    return df.filter((pl.col("hour") >= lo) & (pl.col("hour") < hi - 24 * H_MS))


FEATURES = ["ret_1", "ret_24", "oi_chg_1", "oi_chg_24", "top_acct", "top_pos", "glob_acct", "taker",
            "top_pos_chg_24", "glob_acct_chg_24", "taker_24", "oi_vs_price_24"]


def ic_table(df: pl.DataFrame) -> pl.DataFrame:
    df = df.with_columns(year=pl.from_epoch("hour", "ms").dt.year(), month=pl.from_epoch("hour", "ms").dt.strftime("%Y-%m"))
    out = []
    for tgt in ("fwd_4", "fwd_24"):
        for f in FEATURES:
            x = df.select("hour", "year", "month", f, tgt).drop_nulls().drop_nans()
            x = x.with_columns(rf=pl.col(f).rank().over("hour"), rt=pl.col(tgt).rank().over("hour"),
                               n=pl.len().over("hour")).filter(pl.col("n") >= 20)
            ic = x.group_by("hour", "year", "month").agg(pl.corr("rf", "rt").alias("ic"))
            row = {"target": tgt, "feature": f}
            for y in (2024, 2025):
                v = ic.filter(pl.col("year") == y)["ic"].drop_nans()
                mo = ic.filter(pl.col("year") == y).group_by("month").agg(pl.col("ic").mean())["ic"]
                row[f"ic_{y}"] = round(float(v.mean()), 4)
                row[f"months_same_sign_{y}"] = f"{int((np.sign(mo) == np.sign(v.mean())).sum())}/{len(mo)}"
            out.append(row)
    return pl.DataFrame(out).with_columns(stable=(pl.col("ic_2024") * pl.col("ic_2025") > 0)).sort(
        pl.min_horizontal(pl.col("ic_2024").abs(), pl.col("ic_2025").abs()), descending=True)


def main():
    syms = [s.strip() for s in (config.DATA_DIR / "metrics_symbols.txt").read_text().split()]
    df = panel(syms)
    print("rows", df.height, "symbols", df["symbol"].n_unique())
    with pl.Config(tbl_rows=40, tbl_cols=12, tbl_width_chars=200):
        print(ic_table(df))


if __name__ == "__main__":
    main()
