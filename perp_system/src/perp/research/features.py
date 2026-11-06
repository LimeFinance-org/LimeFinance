"""Causal minute features and candidate entry events (PLAN.md 5.1, 5.2).

Every value at row i uses bars <= i only (rolling windows end at i; nothing is
centred or back-filled). tests/test_features.py poisons data after i and checks
that features and events up to i do not change.
"""
from __future__ import annotations

import numpy as np

EPS = 1e-12


def _roll_sum(x: np.ndarray, w: int) -> np.ndarray:
    """Trailing sum over w rows (NaN-aware: NaN counts as 0); first w-1 rows NaN."""
    z = np.nan_to_num(x)
    cs = np.cumsum(z, axis=0)
    out = np.full_like(cs, np.nan, dtype=float)
    out[w - 1:] = cs[w - 1:]
    out[w:] -= cs[:-w]
    return out


def _roll_mean(x, w):
    return _roll_sum(x, w) / w


def _roll_max(x: np.ndarray, w: int) -> np.ndarray:
    from numpy.lib.stride_tricks import sliding_window_view
    out = np.full(x.shape, np.nan)
    if len(x) >= w:
        out[w - 1:] = np.nanmax(sliding_window_view(x, w, axis=0), axis=-1)
    return out


def _roll_min(x, w):
    return -_roll_max(-x, w)


def _lag(x, k):
    out = np.full_like(x, np.nan, dtype=float)
    out[k:] = x[:-k]
    return out


def symbol_features(o, h, l, c, qv, taker_qv, count) -> dict[str, np.ndarray]:
    """Per-symbol 1m features; all arrays aligned with the input bars."""
    with np.errstate(divide="ignore", invalid="ignore"):
        lc = np.log(c)
        r1 = np.r_[np.nan, np.diff(lc)]
        f: dict[str, np.ndarray] = {}
        for k in (1, 5, 15, 60, 240):
            f[f"ret_{k}"] = lc - _lag(lc, k)
        for w in (15, 60, 240):
            f[f"vol_{w}"] = np.sqrt(_roll_mean(r1 ** 2, w))
        prev_c = _lag(c, 1)
        tr = np.nanmax(np.vstack([h - l, np.abs(h - prev_c), np.abs(l - prev_c)]), axis=0)
        f["atr_60"] = _roll_mean(tr, 60)                       # price units, used for stops
        f["atr_rel_60"] = f["atr_60"] / c
        for w in (60, 240):
            hi, lo = _roll_max(h, w), _roll_min(l, w)
            f[f"range_pos_{w}"] = (c - lo) / (hi - lo + EPS * c)
            f[f"range_rel_{w}"] = (hi - lo) / c
        qv_day = _roll_mean(qv, 1440)
        f["qv_z_5"] = np.log((_roll_mean(qv, 5) + 1) / (qv_day + 1))
        f["qv_z_60"] = np.log((_roll_mean(qv, 60) + 1) / (qv_day + 1))
        for w in (5, 15, 60):
            f[f"taker_buy_{w}"] = _roll_sum(taker_qv, w) / (_roll_sum(qv, w) + EPS)
        f["trades_z_15"] = np.log((_roll_mean(count, 15) + 1) / (_roll_mean(count, 1440) + 1))
        f["qv_1440"] = qv_day                                   # liquidity (USDT per minute)
        # breakout state against the PREVIOUS window (excludes the current bar)
        for w in (60, 240):
            f[f"brk_up_{w}"] = (c > _lag(_roll_max(h, w), 1)).astype(float)
            f[f"brk_dn_{w}"] = (c < _lag(_roll_min(l, w), 1)).astype(float)
        f["shock_z"] = r1 / (_lag(f["vol_60"], 1) + EPS)
    return f


EVENT_TYPES = ("breakout_60", "breakout_240", "shock")


def candidate_events(f: dict[str, np.ndarray], min_gap: int = 15) -> tuple[np.ndarray, np.ndarray]:
    """Rows where something happened worth evaluating, with an event-type code.

    - breakout of the previous 60/240-minute range with above-normal volume
    - shock: 1-minute move > 4 sigma of the last hour (both continuation and reversal
      are evaluated by giving the model both directions)
    Events of one symbol closer than min_gap minutes are thinned (keep the first).
    """
    vol_ok = np.nan_to_num(f["qv_z_5"], nan=-9) > 0.5
    b60 = ((f["brk_up_60"] + f["brk_dn_60"]) > 0) & vol_ok
    b240 = ((f["brk_up_240"] + f["brk_dn_240"]) > 0) & vol_ok
    shock = np.abs(np.nan_to_num(f["shock_z"])) > 4.0
    etype = np.full(len(b60), -1, np.int8)
    etype[shock] = 2
    etype[b60] = 0
    etype[b240] = 1
    rows = np.flatnonzero(etype >= 0)
    keep, last = [], -10**9
    for r in rows:
        if r - last >= min_gap:
            keep.append(r)
            last = r
    keep = np.array(keep, dtype=np.int64)
    return keep, etype[keep]
