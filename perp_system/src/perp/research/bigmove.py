"""Research iteration 6: catch the big movers (user request) with breakouts and
trailing stops on 1h bars, development period only.

Entry at the close of hour i (data <= i): close breaks the highest high (long)
or lowest low (short) of the previous N hours, 24h quote volume >= vr x its
7-day hourly average x 24, symbol in that day's universe and 20x allowed.
Fill at open[i+1] with slippage + taker fee.
Exit (checked every hour, stop before anything else, gap -> open):
  initial stop  entry -/+ k_init x ATR(24h)
  trailing stop best close since entry -/+ k_trail x ATR, ratcheted at closes
  time stop     after H hours at the close
Portfolio: risk `risk` of equity per trade at the initial stop, at most
`max_pos` concurrent positions, total notional <= 20,000, compounding.

    python -m perp.research.bigmove
"""
from __future__ import annotations

import itertools
from datetime import date

import numpy as np
import polars as pl
from numba import njit

from perp import config
from perp.data.exchange_rules import load_rules

H_MS = 3_600_000
DAY_MS = 86_400_000
DEV_FIRST, DEV_LAST = date(2024, 1, 1), date(2025, 12, 31)


def load_hourly(syms):
    out = {}
    for s in syms:
        f = config.PARQUET_DIR / "derived" / "1h" / f"{s}.parquet"
        if f.exists():
            out[s] = pl.read_parquet(f)
    return out


@njit(cache=True)
def sim_symbol(o, h, l, c, atr, sig, slip, N_side, k_init, k_trail, H, taker):
    """sig[i] in {-1,0,1} decided at close of i. One position at a time per symbol.
    Returns arrays of (entry_idx, exit_idx, side, net_ret, init_stop_frac)."""
    T = o.shape[0]
    ent = np.empty(T, np.int64); ext = np.empty(T, np.int64); sd = np.empty(T, np.int64)
    rt = np.empty(T); sf = np.empty(T)
    n = 0
    i = 0
    while i < T - 1:
        d = sig[i]
        if d == 0 or not np.isfinite(atr[i]) or atr[i] <= 0 or not np.isfinite(o[i + 1]):
            i += 1
            continue
        e = i + 1
        entry = o[e] * (1 + d * slip)
        stop = entry - d * k_init * atr[i]
        best = entry
        exit_px = np.nan
        j = e
        while j < T:
            if not np.isfinite(o[j]):
                exit_px = c[j - 1]          # data gap: assume exit at last close (rare)
                break
            # stop check (gap -> open)
            if d > 0 and l[j] <= stop:
                exit_px = min(o[j], stop) * (1 - slip)
                break
            if d < 0 and h[j] >= stop:
                exit_px = max(o[j], stop) * (1 + slip)
                break
            if j - e + 1 >= H:
                exit_px = c[j] * (1 - d * slip)
                break
            # ratchet trailing stop at the close
            if d > 0:
                best = max(best, c[j])
                stop = max(stop, best - k_trail * atr[i])
            else:
                best = min(best, c[j])
                stop = min(stop, best + k_trail * atr[i])
            j += 1
        if not np.isfinite(exit_px):
            break
        ent[n] = e; ext[n] = j; sd[n] = d
        rt[n] = d * (exit_px - entry) / entry - taker - taker * exit_px / entry
        sf[n] = k_init * atr[i] / entry
        n += 1
        i = j          # next signal only after the exit bar
    return ent[:n], ext[:n], sd[:n], rt[:n], sf[:n]


def signals(df: pl.DataFrame, N: int, vr: float, allow_short: bool) -> tuple[np.ndarray, ...]:
    o, h, l, c = (df[x].to_numpy() for x in ("open", "high", "low", "close"))
    qv = df["quote_volume"].to_numpy()
    prev_c = np.r_[np.nan, c[:-1]]
    tr = np.nanmax(np.vstack([h - l, np.abs(h - prev_c), np.abs(l - prev_c)]), axis=0)
    atr = pl.Series(tr).rolling_mean(24).to_numpy()
    hh = pl.Series(h).rolling_max(N).shift(1).to_numpy()
    ll = pl.Series(l).rolling_min(N).shift(1).to_numpy()
    v24 = pl.Series(qv).rolling_sum(24).to_numpy()
    v7d = pl.Series(qv).rolling_mean(24 * 7).to_numpy() * 24
    vol_ok = v24 >= vr * v7d
    sig = np.zeros(len(c), np.int64)
    sig[(c > hh) & vol_ok] = 1
    if allow_short:
        sig[(c < ll) & vol_ok] = -1
    return o, h, l, c, atr, sig


def trades_for(params, hourly, member, rules, fade=False):
    N, vr, k_init, k_trail, H, short = params
    rows = []
    for s, df in hourly.items():
        if s not in rules or rules[s].tiers[0].max_leverage < config.LEVERAGE:
            continue
        o, h, l, c, atr, sig = signals(df, N, vr, short)
        t = df["open_time"].to_numpy()
        day = (t // DAY_MS) * DAY_MS
        mem = np.array([(s, int(d)) in member for d in day])
        sig = np.where(mem, -sig if fade else sig, 0)
        e, x, d, r, sf = sim_symbol(o, h, l, c, atr, sig, 0.0005, 0, k_init, k_trail, H, config.TAKER_FEE)
        for k in range(len(e)):
            rows.append((s, int(t[e[k]]), int(t[min(x[k], len(t) - 1)]) + H_MS, int(d[k]), float(r[k]), float(sf[k])))
    return pl.DataFrame(rows, schema=["symbol", "t_in", "t_out", "side", "ret", "stop_frac"], orient="row")


def portfolio(tr: pl.DataFrame, risk=0.005, max_pos=8, cap=20_000.0, eq0=1_000.0):
    """Event-driven equity with entries/exits in time order; skips entries when full."""
    ev = sorted([(r["t_in"], 1, i) for i, r in enumerate(tr.iter_rows(named=True))] +
                [(r["t_out"], 0, i) for i, r in enumerate(tr.iter_rows(named=True))])
    eq, peak, mdd = eq0, eq0, 0.0
    open_ = {}
    rets, sfs, syms = tr["ret"].to_list(), tr["stop_frac"].to_list(), tr["symbol"].to_list()
    taken = 0
    for t, kind, i in ev:
        if kind == 1:
            if len(open_) >= max_pos or any(syms[j] == syms[i] for j in open_):
                continue
            notional = min(eq * risk / max(sfs[i], 1e-4), cap - sum(open_.values()))
            if notional < 5:
                continue
            open_[i] = notional
            taken += 1
        elif i in open_:
            eq += open_.pop(i) * rets[i]
            peak = max(peak, eq)
            mdd = max(mdd, 1 - eq / peak)
    return eq, mdd, taken


def main(fade=False):
    rules = load_rules()
    u = pl.read_parquet(config.DATA_DIR / "universe.parquet").filter(
        (pl.col("day") >= DEV_FIRST) & (pl.col("day") <= DEV_LAST))
    member = set(zip(u["symbol"].to_list(), u["day_ms"].to_list()))
    hourly = load_hourly(sorted(u["symbol"].unique().to_list()))
    lo = int(np.datetime64(DEV_FIRST, "ms").astype(np.int64)) - 10 * DAY_MS
    hi = int(np.datetime64(DEV_LAST, "ms").astype(np.int64)) + DAY_MS
    hourly = {s: d.filter((pl.col("open_time") >= lo) & (pl.col("open_time") < hi)) for s, d in hourly.items()}
    res = []
    grid = itertools.product((24, 72, 168), (1.5, 2.5), (2.0, 3.0), (3.0, 5.0, 8.0), (72, 240), (False, True))
    if fade:   # mean reversion: tight trailing = take profit early, short holds
        grid = itertools.product((24, 72, 168), (1.5, 2.5), (1.5, 2.0, 3.0), (1.0, 2.0, 3.0), (6, 24, 72), (True,))
    for params in grid:
        tr = trades_for(params, hourly, member, rules, fade)
        if tr.height < 50:
            continue
        tr = tr.with_columns(year=pl.from_epoch("t_in", "ms").dt.year())
        by_y = {y: round(float(g["ret"].mean()) * 100, 3) for (y,), g in tr.group_by("year")}
        eq, mdd, taken = portfolio(tr)
        top = tr["ret"].sort(descending=True)
        res.append({"N": params[0], "vr": params[1], "k_init": params[2], "k_trail": params[3], "H": params[4],
                    "short": params[5], "trades": tr.height, "mean_%": round(tr["ret"].mean() * 100, 3),
                    "win_%": round((tr["ret"] > 0).mean() * 100, 1), "y2024_%": by_y.get(2024), "y2025_%": by_y.get(2025),
                    "top1%_share": round(float(top[: max(1, tr.height // 100)].sum() / max(tr["ret"].filter(tr["ret"] > 0).sum(), 1e-9)), 2),
                    "port_equity": round(eq, 1), "port_mdd_%": round(mdd * 100, 1), "taken": taken})
    df = pl.DataFrame(res).sort("port_equity", descending=True)
    df.write_csv(config.DATA_DIR / f"bigmove_grid_dev{'_fade' if fade else ''}.csv")
    with pl.Config(tbl_rows=25, tbl_cols=20, tbl_width_chars=250):
        print(df.head(20))
        print("configs", df.height, "with both dev years positive:",
              df.filter((pl.col("y2024_%") > 0) & (pl.col("y2025_%") > 0)).height)


if __name__ == "__main__":
    import sys
    main(fade="fade" in sys.argv)
