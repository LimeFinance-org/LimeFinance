import numpy as np
import polars as pl

from perp.universe import DAY_MS, build_universe

D0 = 1_640_995_200_000  # 2022-01-01


def synth(n_days=200, seed=0):
    rng = np.random.default_rng(seed)
    rows = []
    for sym, start, qv in [("AAAUSDT", 0, 5e7), ("BBBUSDT", 0, 3e7), ("NEWUSDT", 150, 9e7),
                           ("TSLAUSDT", 0, 9e8), ("USDCUSDT", 0, 9e8), ("DIEUSDT", 0, 4e7)]:
        for i in range(start, n_days):
            if sym == "DIEUSDT" and i > 120:
                break
            rows.append((sym, D0 + i * DAY_MS, qv * rng.uniform(0.8, 1.2), 1.0))
    return pl.DataFrame(rows, schema=["symbol", "day_ms", "quote_volume", "close"], orient="row")


def test_rules():
    u = build_universe(synth(), excluded={"TSLAUSDT"}, min_listing_days=90, max_size=10)
    syms = set(u["symbol"])
    assert "TSLAUSDT" not in syms and "USDCUSDT" not in syms
    assert u.filter(pl.col("symbol") == "NEWUSDT").is_empty()      # listed < 90 days
    assert u["age_days"].min() >= 90
    die = u.filter(pl.col("symbol") == "DIEUSDT")
    # last bar on day 120 -> eligible through day 121 only (needs bars on 3 previous days)
    assert die["day_ms"].max() == D0 + 121 * DAY_MS


def test_no_lookahead():
    """Poison every bar on/after day D: the universe for days <= D must not change."""
    base = synth()
    cut = D0 + 140 * DAY_MS
    poisoned = base.with_columns(
        pl.when(pl.col("day_ms") >= cut).then(pl.col("quote_volume") * 1e-6 + 1).otherwise(pl.col("quote_volume"))
        .alias("quote_volume"))
    a = build_universe(base, excluded=set(), min_listing_days=90).filter(pl.col("day_ms") <= cut)
    b = build_universe(poisoned, excluded=set(), min_listing_days=90).filter(pl.col("day_ms") <= cut)
    assert a.equals(b)


def test_listing_date_before_data_start_counts():
    import datetime as dt
    base = synth()
    listing = pl.DataFrame({"symbol": ["AAAUSDT", "BBBUSDT"],
                            "listing_date": [dt.date(2020, 1, 1), dt.date(2021, 12, 1)]})
    u = build_universe(base, excluded=set(), min_listing_days=365, listing=listing)
    assert set(u["symbol"]) == {"AAAUSDT"}                      # BBB only ~1 year old by day 199
    assert u["day_ms"].min() == D0 + 7 * DAY_MS                 # needs 7 days of volume history
