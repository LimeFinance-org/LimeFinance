"""Build the monthly candidate dataset: causal features + exit-grid labels.

    python -m perp.research.dataset 2024-01 2026-08      # never touches the sealed window

For month M:
  * symbols = point-in-time universe members on any day of M; an event is kept
    only if its symbol was in the universe on the event's day
  * bars    = [M start - 2 days warm-up, M end + max hold), end capped at the seal
    (labels whose path would cross the seal come out NaN and are dropped = purge)
  * every event is evaluated long AND short; labels for all SL x TP x HOLD
    policies (perp.research.labels) with slippage from the engine's model
"""
from __future__ import annotations

import sys
import time
from datetime import datetime, timezone

import numpy as np
import polars as pl

from perp import config
from perp.data.exchange_rules import load_rules
from perp.data.loader import load_minutes
from perp.research.features import candidate_events, symbol_features
from perp.research.labels import HOLD, SL_K, TP_M, make_labels
from perp.sim.engine import SlippageModel

MIN_MS = 60_000
DAY_MS = 86_400_000
OUT = config.DATA_DIR / "datasets" / "v1"
ASSUMED_NOTIONAL = 2_000.0          # for the impact part of slippage in labels
LABEL_COLS = [f"r_{a}_{b}_{q}" for a in range(len(SL_K)) for b in range(len(TP_M)) for q in range(len(HOLD))]


def _ms(y, m):
    return int(datetime(y, m, 1, tzinfo=timezone.utc).timestamp() * 1000)


def _load_extra(symbols, start, end):
    """taker buy quote volume and trade count (not part of engine Bars)."""
    from perp.data.loader import _files, _months, _read
    base = config.PARQUET_DIR
    T = (end - start) // MIN_MS
    tq = np.full((T, len(symbols)), np.nan)
    cnt = np.full((T, len(symbols)), np.nan)
    for j, s in enumerate(symbols):
        k = _read(_files("klines", s, "1m", _months(start, end), base),
                  ["open_time", "taker_buy_quote_volume", "count"], "open_time", start, end)
        if k is not None and len(k):
            idx = (k["open_time"].to_numpy() - start) // MIN_MS
            tq[idx, j] = k["taker_buy_quote_volume"].to_numpy()
            cnt[idx, j] = k["count"].to_numpy().astype(float)
    return tq, cnt


def build_month(y: int, m: int, universe: pl.DataFrame, rules) -> pl.DataFrame:
    m_start = _ms(y, m)
    m_end = _ms(y + (m == 12), m % 12 + 1)
    start = m_start - 2 * DAY_MS
    end = min(m_end + int(HOLD.max()) * MIN_MS + MIN_MS, config.SEALED_FROM_MS)
    if m_start >= config.SEALED_FROM_MS:
        raise ValueError("month is inside the sealed window")
    um = universe.filter((pl.col("day_ms") >= m_start) & (pl.col("day_ms") < m_end))
    symbols = sorted(set(um["symbol"].to_list()) | {"BTCUSDT"})
    member = set(zip(um["symbol"].to_list(), um["day_ms"].to_list()))
    bars = load_minutes(symbols, start, end)
    tq, cnt = _load_extra(symbols, start, end)
    T = len(bars.times)
    slip = SlippageModel()

    feats = {}
    for j, s in enumerate(symbols):
        feats[s] = symbol_features(bars.open[:, j], bars.high[:, j], bars.low[:, j], bars.close[:, j],
                                   bars.quote_volume[:, j], tq[:, j], cnt[:, j])
    # market context (same timestamp, causal)
    btc = feats["BTCUSDT"]
    r60 = np.vstack([feats[s]["ret_60"] for s in symbols]).T
    day_idx = (bars.times // DAY_MS) * DAY_MS
    mem = np.array([[(s, int(d)) in member for s in symbols] for d in np.unique(day_idx)])
    day_pos = np.searchsorted(np.unique(day_idx), day_idx)
    mem_rows = mem[day_pos]
    with np.errstate(invalid="ignore"):
        breadth = np.nansum((r60 > 0) & mem_rows, axis=1) / np.maximum(mem_rows.sum(1), 1)
    # last settled funding per symbol, as of each minute
    fund = np.full((T, len(symbols)), np.nan)
    for t, rates in bars.funding.items():
        i = (t - start) // MIN_MS
        if 0 <= i < T:
            for s, r in rates.items():
                fund[i, symbols.index(s)] = r
    for j in range(len(symbols)):  # forward fill (past values only)
        col = fund[:, j]
        mask = ~np.isnan(col)
        idx = np.where(mask, np.arange(T), 0)
        np.maximum.accumulate(idx, out=idx)
        fund[:, j] = np.where(mask[idx], col[idx], np.nan)
    tod = ((bars.times % DAY_MS) // MIN_MS).astype(float)
    dow = ((bars.times // DAY_MS + 4) % 7).astype(float)          # 1970-01-01 was Thursday

    frames = []
    for j, s in enumerate(symbols):
        f = feats[s]
        rows, etype = candidate_events(f)
        in_month = (bars.times[rows] >= m_start) & (bars.times[rows] < m_end)
        is_member = np.array([(s, int(d)) in member for d in day_idx[rows]], dtype=bool)
        keep = in_month & is_member & np.isfinite(f["atr_60"][rows]) & (f["atr_60"][rows] > 0)
        rows, etype = rows[keep], etype[keep]
        if not len(rows):
            continue
        n = len(rows)
        vol = np.nan_to_num(f["vol_60"][rows], nan=0.002)
        part = ASSUMED_NOTIONAL / np.maximum(np.nan_to_num(f["qv_1440"][rows]), 1.0)
        base = slip.base_bps * 1e-4 + slip.impact_k * vol * np.sqrt(part)
        tick = rules[s].tick_size if s in rules else 0.0
        both = np.r_[rows, rows]
        side = np.r_[np.ones(n, np.int64), -np.ones(n, np.int64)]
        sl = np.r_[base, base]
        atr = np.r_[f["atr_60"][rows], f["atr_60"][rows]]
        ret, _ = make_labels(bars.open[:, j], bars.high[:, j], bars.low[:, j], bars.close[:, j], both, side, atr,
                             tick, sl, sl, sl + slip.stop_extra_bps * 1e-4)
        rec = {"time": bars.times[both] + MIN_MS,              # decision at bar close
               "symbol": np.full(2 * n, s), "side": side, "etype": np.r_[etype, etype].astype(np.int8)}
        for k, v in f.items():
            if k.startswith("brk_"):
                continue
            rec[k] = v[both].astype(np.float32)
        rec["slip"] = sl.astype(np.float32)
        rec["btc_ret_15"] = btc["ret_15"][both].astype(np.float32)
        rec["btc_ret_60"] = btc["ret_60"][both].astype(np.float32)
        rec["btc_vol_60"] = btc["vol_60"][both].astype(np.float32)
        rec["rel_ret_60"] = (f["ret_60"][both] - btc["ret_60"][both]).astype(np.float32)
        rec["breadth_60"] = breadth[both].astype(np.float32)
        rec["funding"] = fund[both, j].astype(np.float32)
        rec["tod"] = tod[both].astype(np.float32)
        rec["dow"] = dow[both].astype(np.float32)
        flat = ret.reshape(2 * n, -1).astype(np.float32)
        for c, name in enumerate(LABEL_COLS):
            rec[name] = flat[:, c]
        frames.append(pl.DataFrame(rec))
    df = pl.concat(frames) if frames else pl.DataFrame()
    if len(df):
        df = df.filter(pl.all_horizontal(pl.col(LABEL_COLS).is_not_nan()))   # purge incomplete paths
        uni = universe.select("symbol", "day_ms", "rank", "age_days")
        df = (df.with_columns(day_ms=(pl.col("time") - MIN_MS) // DAY_MS * DAY_MS)
                .join(uni, on=["symbol", "day_ms"], how="left").drop("day_ms"))
    return df.sort("time", "symbol", "side") if len(df) else df


def main(argv=None) -> int:
    a, b = (argv or sys.argv[1:])[:2]
    y, m = map(int, a.split("-"))
    y2, m2 = map(int, b.split("-"))
    universe = pl.read_parquet(config.DATA_DIR / "universe.parquet")
    rules = load_rules()
    OUT.mkdir(parents=True, exist_ok=True)
    while (y, m) <= (y2, m2):
        out = OUT / f"{y:04d}-{m:02d}.parquet"
        if not out.exists():
            t = time.time()
            df = build_month(y, m, universe, rules)
            df.write_parquet(out, compression="zstd")
            print(f"{y:04d}-{m:02d} rows={df.height} sec={time.time() - t:.0f}", flush=True)
        y, m = (y + (m == 12), m % 12 + 1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
