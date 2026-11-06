"""Load Parquet minute bars into dense engine chunks, with the holdout seal enforced.

Any request touching data at or after config.SEALED_FROM_MS raises unless the
process holds the unlock token (set only by research/holdout_runner.py after
PROTOCOL.md is frozen). This keeps development code physically unable to peek
at the sealed forward-test window (PLAN.md 3.1, item 8).
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import polars as pl

from perp import config
from perp.sim.engine import Bars

MIN_MS = 60_000


class SealedDataError(PermissionError):
    pass


def check_seal(end_ms: int) -> None:
    if end_ms > config.SEALED_FROM_MS and os.environ.get(config.HOLDOUT_UNLOCK_ENV) != "1":
        raise SealedDataError(
            f"requested data up to {datetime.fromtimestamp(end_ms / 1000, timezone.utc):%Y-%m-%d %H:%M} "
            f"but everything from {config.HOLDOUT_START} is sealed for the holdout run")


def _months(start_ms: int, end_ms: int) -> list[str]:
    s = datetime.fromtimestamp(start_ms / 1000, timezone.utc).replace(day=1)
    e = datetime.fromtimestamp((end_ms - 1) / 1000, timezone.utc)
    out = []
    while (s.year, s.month) <= (e.year, e.month):
        out.append(f"{s.year:04d}-{s.month:02d}")
        s = s.replace(year=s.year + (s.month == 12), month=s.month % 12 + 1)
    return out


def _files(dataset: str, symbol: str, interval: str | None, months: list[str], base: Path) -> list[Path]:
    sub = f"{symbol}/{interval}" if interval else symbol
    out = []
    for m in months:
        mf = base / "monthly" / dataset / sub / f"{symbol}-{interval + '-' if interval else ''}{m}.parquet"
        if dataset == "fundingRate":
            mf = base / "monthly" / dataset / symbol / f"{symbol}-fundingRate-{m}.parquet"
        if mf.exists():
            out.append(mf)
        else:
            out += sorted((base / "daily" / dataset / sub).glob(f"{symbol}-*{m}-*.parquet"))
        if interval:  # gap fills (perp.data.gapfill)
            out += sorted((base / "patch" / dataset / sub).glob(f"{symbol}-{interval}-{m}-*.parquet"))
    return out


def _read(files: list[Path], cols: list[str], tcol: str, start_ms: int, end_ms: int) -> pl.DataFrame | None:
    if not files:
        return None
    df = pl.concat([pl.read_parquet(f, columns=cols) for f in files], how="vertical_relaxed")
    return df.filter((pl.col(tcol) >= start_ms) & (pl.col(tcol) < end_ms)).unique(tcol, keep="last").sort(tcol)


def load_minutes(symbols: list[str], start_ms: int, end_ms: int, base: Path | None = None) -> Bars:
    """Dense [T, S] minute bars for [start_ms, end_ms). Missing minutes stay NaN
    (no interpolation: the engine does not trade a symbol without a bar)."""
    check_seal(end_ms)
    base = base or config.PARQUET_DIR
    times = np.arange(start_ms, end_ms, MIN_MS, dtype=np.int64)
    T, S = len(times), len(symbols)
    mk = lambda: np.full((T, S), np.nan)
    o, h, l, c, qv, mh, ml, mc = (mk() for _ in range(8))
    funding: dict[int, dict[str, float]] = {}
    months = _months(start_ms, end_ms)
    for j, sym in enumerate(symbols):
        k = _read(_files("klines", sym, "1m", months, base),
                  ["open_time", "open", "high", "low", "close", "quote_volume"], "open_time", start_ms, end_ms)
        if k is not None and len(k):
            idx = ((k["open_time"].to_numpy() - start_ms) // MIN_MS).astype(np.int64)
            o[idx, j], h[idx, j], l[idx, j], c[idx, j] = (k[x].to_numpy() for x in ("open", "high", "low", "close"))
            qv[idx, j] = k["quote_volume"].to_numpy()
        m = _read(_files("markPriceKlines", sym, "1m", months, base),
                  ["open_time", "high", "low", "close"], "open_time", start_ms, end_ms)
        if m is not None and len(m):
            idx = ((m["open_time"].to_numpy() - start_ms) // MIN_MS).astype(np.int64)
            mh[idx, j], ml[idx, j], mc[idx, j] = (m[x].to_numpy() for x in ("high", "low", "close"))
        else:  # mark-price archive missing: fall back to last price (documented approximation)
            mh[:, j], ml[:, j], mc[:, j] = h[:, j], l[:, j], c[:, j]
        f = _read(_files("fundingRate", sym, None, months, base),
                  ["time", "last_funding_rate"], "time", start_ms, end_ms)
        if f is not None:
            for t, r in zip(f["time"].to_list(), f["last_funding_rate"].to_list()):
                funding.setdefault((t // MIN_MS) * MIN_MS, {})[sym] = float(r)
    return Bars(times, list(symbols), o, h, l, c, qv, mh, ml, mc, funding)
