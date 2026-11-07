"""Research iteration 10: can ranging coins be picked in advance for a hedged
two-way grid (the user's strategy), and how much does that help?

Part A (hourly): is "ranging" persistent? Efficiency ratio ER = |net move| / path
over the past 24/72/168h vs ER and |return| over the next 24h, cross-sectionally.

Part B (1-minute, daily sessions): a neutral two-way grid around the 00:00 UTC
open. Target inventory = -clip(floor((P - P0) / g), -N, N) units (long below the
anchor, short above), each unit = 1/N of the session notional. Fills are limit
orders at the grid levels, maker fee; inventory moves are driven by the 1m
close path only (conservative: fewer round trips than reality). Everything is
closed at the session end (taker + slippage). g = k x past-24h hourly ATR%.
Session PnL is reported as a fraction of the session notional.

Selection rules compared per day (choose 20 of the universe):
  all       - every eligible coin
  past_er   - lowest past-72h efficiency ratio (what can be done in real time)
  oracle    - lowest NEXT-24h efficiency ratio (uses the future: upper bound only)

    python -m perp.research.regime
"""
from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import polars as pl
from numba import njit

from perp import config
from perp.data.loader import load_minutes
from perp.research.model import _shift

H_MS = 3_600_000
DAY_MS = 86_400_000
DEV = ("2024-01", "2025-12")


def hourly_panel(syms):
    frames = []
    for s in syms:
        f = config.PARQUET_DIR / "derived" / "1h" / f"{s}.parquet"
        if not f.exists():
            continue
        d = pl.read_parquet(f).select("open_time", "open", "high", "low", "close").with_columns(symbol=pl.lit(s))
        frames.append(d)
    df = pl.concat(frames).sort("symbol", "open_time")
    lc = pl.col("close").log()
    step = lc.diff().abs()
    out = df.with_columns(
        step=step.over("symbol"),
        tr_pct=((pl.col("high") - pl.col("low")) / pl.col("close")),
    )
    exprs = []
    for L in (24, 72, 168):
        exprs.append(((lc - lc.shift(L)).abs() / pl.col("step").rolling_sum(L)).over("symbol").alias(f"er_{L}"))
    exprs += [
        pl.col("tr_pct").rolling_mean(24).over("symbol").alias("atr_24"),
        (lc - lc.shift(24)).over("symbol").alias("ret_past_24"),
        # future (targets only)
        ((lc.shift(-24) - lc).abs() / pl.col("step").shift(-24).rolling_sum(24, min_samples=24)
         .shift(-0)).over("symbol").alias("_tmp"),
    ]
    out = out.with_columns(exprs)
    # next-24h ER computed explicitly: path over hours t+1..t+24
    out = out.with_columns(
        fut_path=pl.col("step").rolling_sum(24).shift(-24).over("symbol"),
        fut_ret=(lc.shift(-24) - lc).over("symbol"),
    ).with_columns(fut_er=pl.col("fut_ret").abs() / pl.col("fut_path"),
                   vol_ratio_fut=pl.col("fut_ret").abs() / (pl.col("atr_24") * np.sqrt(24)))
    return out.drop("_tmp")


def part_a(df: pl.DataFrame, member: set):
    d = df.with_columns(day_ms=(pl.col("open_time") // DAY_MS) * DAY_MS)
    d = d.filter(((pl.col("open_time") % DAY_MS) == DAY_MS - H_MS))            # decision at 23:00-24:00 close
    d = d.with_columns(day_next=pl.col("day_ms") + DAY_MS)
    keep = [(s, int(x) + DAY_MS) in member for s, x in zip(d["symbol"].to_list(), d["day_ms"].to_list())]
    d = d.filter(pl.Series(keep)).drop_nulls(["er_72", "fut_er", "atr_24"]).drop_nans(["er_72", "fut_er"])
    print("Part A rows (symbol-days):", d.height)
    for f in ("er_24", "er_72", "er_168", "atr_24"):
        x = d.with_columns(rf=pl.col(f).rank().over("day_ms"), rt=pl.col("fut_er").rank().over("day_ms"),
                           rv=pl.col("vol_ratio_fut").rank().over("day_ms"))
        ic = x.group_by("day_ms").agg(pl.corr("rf", "rt").alias("ic_er"), pl.corr("rf", "rv").alias("ic_trend"))
        print(f"  {f:7s} -> rank corr with next-24h ER {ic['ic_er'].mean():+.3f} | with next-24h |move|/vol {ic['ic_trend'].mean():+.3f}")
    q = d.with_columns(qe=(pl.col("er_72").rank().over("day_ms") * 5 / (pl.len().over("day_ms") + 1)).floor().cast(pl.Int8))
    big = q.with_columns(big=(pl.col("vol_ratio_fut") > 3).cast(pl.Float64))
    print("  past-72h ER quintile (0 = most ranging) -> next-24h ER, share of big one-way days (|move| > 3 x hourly ATR x sqrt24)")
    print(big.group_by("qe").agg(pl.col("fut_er").mean().round(3), pl.col("big").mean().round(3), pl.len()).sort("qe"))


@njit(cache=True)
def grid_session(c, p0, g, N, maker, taker, slip, stop_levels=0.0):
    """Neutral two-way grid on a close path. Returns pnl per unit session notional."""
    inv = 0          # units, +long / -short; each unit = 1/N of notional at p0
    cash = 0.0       # pnl in price units per unit qty (qty per unit = 1/(N*p0))
    fees = 0.0
    stopped = False
    for t in range(c.shape[0]):
        p = c[t]
        if not np.isfinite(p):
            continue
        if stop_levels > 0 and abs(p / p0 - 1) > (N + stop_levels) * g:
            # hard stop: price left the grid; close the inventory at market and stop the session
            if inv != 0:
                exit_px = p * (1 - slip) if inv > 0 else p * (1 + slip)
                cash += inv * exit_px
                fees += taker * abs(inv) * exit_px
                inv = 0
            stopped = True
            break
        # resting orders: buy at B = p0(1-(inv+1)g), sell at S = p0(1-(inv-1)g); a limit
        # fills only when price trades through it, at the limit price
        while inv < N:
            B = p0 * (1 - (inv + 1) * g)
            if p < B:
                cash -= B
                fees += maker * B
                inv += 1
            else:
                break
        while inv > -N:
            S = p0 * (1 - (inv - 1) * g)
            if p > S:
                cash += S
                fees += maker * S
                inv -= 1
            else:
                break
    last = np.nan
    for t in range(c.shape[0] - 1, -1, -1):
        if np.isfinite(c[t]):
            last = c[t]
            break
    if inv != 0 and not stopped:
        exit_px = last * (1 - slip) if inv > 0 else last * (1 + slip)
        cash += inv * exit_px
        fees += taker * abs(inv) * exit_px
    return (cash - fees) / (N * p0)


def part_b(df: pl.DataFrame, member: set, k=0.5, N=6, pick=20, stop_levels=0.0):
    """daily sessions; returns per-rule daily mean pnl series."""
    feats = df.with_columns(day_ms=(pl.col("open_time") // DAY_MS) * DAY_MS).filter(
        (pl.col("open_time") % DAY_MS) == DAY_MS - H_MS).with_columns(sess=pl.col("day_ms") + DAY_MS)
    feats = feats.select("symbol", "sess", "er_72", "atr_24", "fut_er").drop_nulls().drop_nans()
    rows = []
    y, m = map(int, DEV[0].split("-"))
    y2, m2 = map(int, DEV[1].split("-"))
    while (y, m) <= (y2, m2):
        start = int(datetime(y, m, 1, tzinfo=timezone.utc).timestamp() * 1000)
        ny, nm = _shift(y, m, 1)
        end = int(datetime(ny, nm, 1, tzinfo=timezone.utc).timestamp() * 1000)
        f = feats.filter((pl.col("sess") >= start) & (pl.col("sess") < end))
        f = f.filter(pl.Series([(s, int(d)) in member for s, d in zip(f["symbol"].to_list(), f["sess"].to_list())]))
        syms = sorted(f["symbol"].unique().to_list())
        bars = load_minutes(syms, start, end)
        col = {s: j for j, s in enumerate(bars.symbols)}
        for s, sess, er, atr, fer in f.iter_rows():
            i0 = (sess - start) // 60_000
            c = bars.close[i0:i0 + 1440, col[s]]
            o = bars.open[i0, col[s]]
            if not np.isfinite(o) or np.isnan(c).mean() > 0.05:
                continue
            g = max(k * atr, 0.0015)
            pnl = grid_session(c, o, g, N, config.MAKER_FEE, config.TAKER_FEE, 0.0005, stop_levels)
            rows.append((s, sess, er, fer, pnl))
        y, m = ny, nm
    r = pl.DataFrame(rows, schema=["symbol", "sess", "er_72", "fut_er", "pnl"], orient="row")
    r.write_parquet(config.DATA_DIR / f"grid_sessions_k{k}_N{N}_s{stop_levels}.parquet")
    out = {}
    for name, key in (("all", None), ("past_er (real-time)", "er_72"), ("oracle next-24h ER (future!)", "fut_er")):
        x = r if key is None else r.with_columns(rk=pl.col(key).rank("ordinal").over("sess")).filter(pl.col("rk") <= pick)
        daily = x.group_by("sess").agg(pl.col("pnl").mean()).sort("sess")["pnl"].to_numpy()
        eq = np.cumprod(1 + daily)
        dd = 1 - eq / np.maximum.accumulate(eq)
        yrs = x.with_columns(yr=pl.from_epoch("sess", "ms").dt.year()).group_by("yr").agg(pl.col("pnl").mean() * 100)
        out[name] = {"mean_session_%": round(float(x["pnl"].mean()) * 100, 3), "win_%": round(float((x["pnl"] > 0).mean()) * 100, 1),
                     "worst_session_%": round(float(x["pnl"].min()) * 100, 1),
                     "compounded_1x_%": round((eq[-1] - 1) * 100, 1), "mdd_1x_%": round(float(dd.max()) * 100, 1),
                     "by_year_mean_%": {int(a): round(float(b), 3) for a, b in yrs.iter_rows()}}
    return out


def main():
    syms = [s.strip() for s in (config.DATA_DIR / "metrics_symbols.txt").read_text().split()]
    u = pl.read_parquet(config.DATA_DIR / "universe.parquet")
    member = set(zip(u["symbol"].to_list(), u["day_ms"].to_list()))
    lo = int(datetime(2023, 12, 1, tzinfo=timezone.utc).timestamp() * 1000)
    hi = int(datetime(2026, 1, 2, tzinfo=timezone.utc).timestamp() * 1000)
    df = hourly_panel(syms).filter((pl.col("open_time") >= lo) & (pl.col("open_time") < hi))
    print("== Part A: is ranging persistent?")
    part_a(df.filter(pl.col("open_time") >= lo + 31 * DAY_MS), member)
    print("== Part B: two-way grid daily sessions (k = 0.5 x hourly ATR spacing, 6 levels each side)")
    import json
    print(json.dumps(part_b(df, member), indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
