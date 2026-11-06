"""Minute-data quality report: completeness, duplicates, zero-volume bars, mark/last alignment.

Counts only (no prices or returns are summarised), so running it over the sealed
window does not leak strategy-relevant information.

    python -m perp.data.qa            -> data/qa_minutes.parquet + summary
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import polars as pl

from perp.config import DATA_DIR, PARQUET_DIR

MIN_MS = 60_000


def _month_bounds(m) -> tuple[int, int]:
    s = datetime(m.year, m.month, 1, tzinfo=timezone.utc)
    e = datetime(m.year + (m.month == 12), m.month % 12 + 1, 1, tzinfo=timezone.utc)
    return int(s.timestamp() * 1000), int(e.timestamp() * 1000)


def _scan(dataset: str, sym: str, m, include_patches: bool = False) -> pl.DataFrame | None:
    tag = f"{m.year:04d}-{m.month:02d}"
    mf = PARQUET_DIR / "monthly" / dataset / sym / "1m" / f"{sym}-1m-{tag}.parquet"
    files = [mf] if mf.exists() else sorted((PARQUET_DIR / "daily" / dataset / sym / "1m").glob(f"{sym}-1m-{tag}-*.parquet"))
    if include_patches:
        files += sorted((PARQUET_DIR / "patch" / dataset / sym / "1m").glob(f"{sym}-1m-{tag}-*.parquet"))
    if not files:
        return None
    df = pl.concat([pl.read_parquet(f) for f in files], how="diagonal_relaxed")
    return df.unique("open_time", keep="first").sort("open_time")


def check(sym: str, m) -> dict:
    lo, hi = _month_bounds(m)
    k = _scan("klines", sym, m, include_patches=True)
    mk = _scan("markPriceKlines", sym, m, include_patches=True)
    row = {"symbol": sym, "month": m, "bars": 0, "dupes": 0, "zero_vol": 0, "first": None, "last": None,
           "gaps": 0, "max_gap_min": 0, "mark_bars": 0, "mark_missing_vs_last": 0, "bad_ohlc": 0}
    if k is not None and len(k):
        t = k["open_time"]
        row.update(bars=k.height, dupes=k.height - t.n_unique(), zero_vol=int((k["quote_volume"] == 0).sum()),
                   first=int(t.min()), last=int(t.max()),
                   bad_ohlc=int(((k["high"] < k[["open", "close"]].max_horizontal()) |
                                 (k["low"] > k[["open", "close"]].min_horizontal())).sum()))
        d = t.sort().diff().drop_nulls() // MIN_MS
        row["gaps"] = int((d > 1).sum())
        row["max_gap_min"] = int(d.max() - 1) if len(d) else 0
        row["expected"] = (min(hi, int(t.max()) + MIN_MS) - max(lo, int(t.min()))) // MIN_MS
    if mk is not None and k is not None:
        row["mark_bars"] = mk.height
        row["mark_missing_vs_last"] = k.join(mk.select("open_time"), on="open_time", how="anti").height
    return row


def main() -> int:
    plan = pl.read_parquet(DATA_DIR / "minute_plan.parquet")
    pairs = list(zip(plan["symbol"].to_list(), plan["m"].to_list()))
    with ThreadPoolExecutor(8) as ex:
        rows = list(ex.map(lambda p: check(*p), pairs))
    df = pl.DataFrame(rows, infer_schema_length=None)
    df.write_parquet(DATA_DIR / "qa_minutes.parquet")
    print("symbol-months", df.height, "| without bars", int((df["bars"] == 0).sum()))
    print(df.select(pl.col("bars").sum().alias("bars"), pl.col("dupes").sum(), pl.col("zero_vol").sum(),
                    pl.col("bad_ohlc").sum(), pl.col("gaps").sum(), pl.col("max_gap_min").max(),
                    pl.col("mark_missing_vs_last").sum()))
    worst = df.filter(pl.col("gaps") > 0).sort("max_gap_min", descending=True).head(10)
    print(worst.select("symbol", "month", "bars", "gaps", "max_gap_min"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
