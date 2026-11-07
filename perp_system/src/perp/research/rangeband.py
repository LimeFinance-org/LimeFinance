"""Research iteration 9: the user's range strategy (top/bottom = mean of the highest
10% highs / lowest 10% lows of the last L bars), with and without protections.

Rules on 1h bars, development years 2024-2025 only:
  bands     computed at the close of bar t from bars t-L+1..t (no look-ahead)
  entry     during bar t+1: buy limit at bottom / sell limit at top; a limit fills
            only if price trades THROUGH it (low < bottom / high > top); a gap
            fills at the open. Maker fee on limit fills.
  exit      take profit at the band middle (limit, maker); optional stop at
            bottom - k*(top-bottom) / top + k*(top-bottom) (stop first, taker,
            gap -> open); optional time stop after H bars (close, taker)
  filters   efficiency ratio over L bars < er_max (ranging market);
            band width >= min_width (covers costs)
Reported: per-trade stats, worst adverse excursion, how often a 20x position
(liquidation ~ -4% for a typical alt) would have been liquidated, and a
risk-sized portfolio (risk per trade at the stop, cap 8 positions).

    python -m perp.research.rangeband
"""
from __future__ import annotations

import itertools

import numpy as np
import polars as pl
from numba import njit

from perp import config
from perp.data.exchange_rules import load_rules
from perp.research.bigmove import DEV_FIRST, DEV_LAST, load_hourly, portfolio

H_MS = 3_600_000
DAY_MS = 86_400_000


def bands(h, l, L, q=0.1):
    """mean of top q of highs / bottom q of lows over the trailing L bars (incl. t)."""
    from numpy.lib.stride_tricks import sliding_window_view
    T = len(h)
    top = np.full(T, np.nan)
    bot = np.full(T, np.nan)
    if T < L:
        return top, bot
    n = max(1, int(L * q))
    hw = np.sort(sliding_window_view(h, L), axis=1)[:, -n:].mean(1)
    lw = np.sort(sliding_window_view(l, L), axis=1)[:, :n].mean(1)
    top[L - 1:] = hw
    bot[L - 1:] = lw
    return top, bot


@njit(cache=True)
def sim(o, h, l, c, top, bot, ok, k_stop, H, maker, taker, slip):
    """One position at a time. Returns entry idx, exit idx, side, net ret, worst adverse
    excursion (fraction of entry), exit code (0 time, 1 stop, 2 target)."""
    T = o.shape[0]
    E = np.empty(T, np.int64); X = np.empty(T, np.int64); D = np.empty(T, np.int64)
    R = np.empty(T); A = np.empty(T); C = np.empty(T, np.int64)
    n = 0
    t = 0
    while t < T - 1:
        if not ok[t] or not np.isfinite(top[t]) or top[t] <= bot[t]:
            t += 1
            continue
        j = t + 1
        if not np.isfinite(o[j]):
            t += 1
            continue
        d = 0
        entry = 0.0
        fee_in = maker
        if o[j] < bot[t]:
            d, entry, fee_in = 1, o[j] * (1 + slip), taker
        elif o[j] > top[t]:
            d, entry, fee_in = -1, o[j] * (1 - slip), taker
        elif l[j] < bot[t]:
            d, entry = 1, bot[t]
        elif h[j] > top[t]:
            d, entry = -1, top[t]
        if d == 0:
            t += 1
            continue
        width = top[t] - bot[t]
        tp = (top[t] + bot[t]) / 2
        stop = (bot[t] - k_stop * width) if d > 0 else (top[t] + k_stop * width)
        use_stop = k_stop > 0
        worst = 0.0
        exit_px = np.nan
        code = 0
        fee_out = taker
        k = j
        while k < T:
            if not np.isfinite(o[k]):
                exit_px = c[k - 1]
                break
            adv = (entry - l[k]) / entry if d > 0 else (h[k] - entry) / entry
            if use_stop:
                hit = (l[k] <= stop) if d > 0 else (h[k] >= stop)
                if hit:
                    ref = min(o[k], stop) if d > 0 else max(o[k], stop)
                    exit_px = ref * (1 - d * slip)
                    worst = max(worst, (entry - ref) / entry * d)
                    code = 1
                    break
            worst = max(worst, adv)
            # target (entry bar included only if it trades through after the fill: be conservative, skip k == j)
            if k > j:
                if (d > 0 and o[k] >= tp) or (d < 0 and o[k] <= tp):
                    exit_px, fee_out, code = o[k], taker, 2
                    break
                if (d > 0 and h[k] > tp) or (d < 0 and l[k] < tp):
                    exit_px, fee_out, code = tp, maker, 2
                    break
            if H > 0 and k - j + 1 >= H:
                exit_px = c[k] * (1 - d * slip)
                code = 0
                break
            k += 1
        if not np.isfinite(exit_px):
            break
        E[n] = j; X[n] = k; D[n] = d; A[n] = worst; C[n] = code
        R[n] = d * (exit_px - entry) / entry - fee_in - fee_out * exit_px / entry
        n += 1
        t = k
    return E[:n], X[:n], D[:n], R[:n], A[:n], C[:n]


def efficiency_ratio(c, L):
    net = np.abs(c - np.r_[np.full(L, np.nan), c[:-L]])
    path = pl.Series(np.abs(np.r_[np.nan, np.diff(c)])).rolling_sum(L).to_numpy()
    return net / path


def run_config(hourly, member, L, k_stop, H, er_max, min_width):
    rows = []
    for s, df in hourly.items():
        o, h, l, c = (df[x].to_numpy() for x in ("open", "high", "low", "close"))
        t = df["open_time"].to_numpy()
        top, bot = bands(h, l, L)
        er = efficiency_ratio(c, L)
        width = (top - bot) / c
        mem = np.array([(s, int(d)) in member for d in (t // DAY_MS) * DAY_MS])
        ok = mem & np.isfinite(top)
        if er_max < 1:
            ok &= np.nan_to_num(er, nan=1) < er_max
        if min_width > 0:
            ok &= np.nan_to_num(width) >= min_width
        e, x, d, r, a, code = sim(o, h, l, c, top, bot, ok, k_stop, H, config.MAKER_FEE, config.TAKER_FEE, 0.0005)
        for i in range(len(e)):
            stop_frac = (k_stop * width[e[i] - 1] + 0.0) if k_stop > 0 else 0.05   # risk unit for sizing
            rows.append((s, int(t[e[i]]), int(t[min(x[i], len(t) - 1)]) + H_MS, int(d[i]), float(r[i]),
                         float(max(stop_frac, 0.002)), float(a[i]), int(code[i])))
    return pl.DataFrame(rows, schema=["symbol", "t_in", "t_out", "side", "ret", "stop_frac", "mae", "code"], orient="row")


def main():
    rules = load_rules()
    u = pl.read_parquet(config.DATA_DIR / "universe.parquet").filter(
        (pl.col("day") >= DEV_FIRST) & (pl.col("day") <= DEV_LAST))
    member = set(zip(u["symbol"].to_list(), u["day_ms"].to_list()))
    syms = [s.strip() for s in (config.DATA_DIR / "metrics_symbols.txt").read_text().split()]
    syms = [s for s in syms if s in rules and rules[s].tiers[0].max_leverage >= config.LEVERAGE]
    hourly = load_hourly(syms)
    lo = int(np.datetime64(DEV_FIRST, "ms").astype(np.int64)) - 10 * DAY_MS
    hi = int(np.datetime64(DEV_LAST, "ms").astype(np.int64)) + DAY_MS
    hourly = {s: d.filter((pl.col("open_time") >= lo) & (pl.col("open_time") < hi)) for s, d in hourly.items()}
    hourly = {s: d for s, d in hourly.items() if d.height > 200}
    variants = []
    for L in (24, 72, 168):
        variants += [(f"L={L} original (no stop)", L, 0.0, 0, 1.0, 0.0)]
        for k, H in itertools.product((0.25, 0.5), (24, 72)):
            variants += [(f"L={L} stop {k}w H{H}", L, k, H, 1.0, 0.0),
                         (f"L={L} stop {k}w H{H} + ER<0.3", L, k, H, 0.3, 0.0),
                         (f"L={L} stop {k}w H{H} + ER<0.3 + width>=2%", L, k, H, 0.3, 0.02)]
    out = []
    for name, L, k, H, er, w in variants:
        tr = run_config(hourly, member, L, k, H, er, w)
        if tr.height < 30:
            continue
        tr = tr.with_columns(year=pl.from_epoch("t_in", "ms").dt.year())
        by_y = {y: round(float(g["ret"].mean()) * 100, 3) for (y,), g in tr.group_by("year")}
        eq, mdd, taken = portfolio(tr, risk=0.01, max_pos=8)
        out.append({"variant": name, "trades": tr.height, "mean_%": round(tr["ret"].mean() * 100, 3),
                    "win_%": round((tr["ret"] > 0).mean() * 100, 1), "y2024": by_y.get(2024), "y2025": by_y.get(2025),
                    "worst_trade_%": round(tr["ret"].min() * 100, 1),
                    "liq@20x_%": round(float((tr["mae"] > 0.04).mean()) * 100, 2),
                    "port_equity": round(eq, 0), "port_mdd_%": round(mdd * 100, 1)})
    df = pl.DataFrame(out)
    df.write_csv(config.DATA_DIR / "rangeband_dev.csv")
    with pl.Config(tbl_rows=60, tbl_cols=12, tbl_width_chars=220, fmt_str_lengths=50):
        print(df.sort("port_equity", descending=True))
        print("both dev years positive:", df.filter((pl.col("y2024") > 0) & (pl.col("y2025") > 0)).height, "/", df.height)


if __name__ == "__main__":
    main()
