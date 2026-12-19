import numpy as np
import pandas as pd

from .config import QuantConfig


def _simulate_vectorized_trailing_side(
    o: np.ndarray,
    h: np.ndarray,
    l: np.ndarray,
    c: np.ndarray,
    atr: np.ndarray,
    side: int,
    min_atr: float,
    cfg: QuantConfig,
) -> tuple:
    """
    Exact bar-accurate Vectorized 24-bar (6-hour max) Chandelier ATR Trailing Profit-Runner.
    Entry is at bar i+1 OPEN (`ep = o[1:m+1]`), and step k=1..24 inspects bars `i+1 .. i+24` (`o[k:m+k]`).
    Conservative intra-bar check on every bar k:
      1) Check PRIOR stop_px FIRST (before updating peak_px from bar k's favorable extreme!).
      2) Only surviving trades update peak excursion & ratchet trailing stop above breakeven+cost.
      3) Any trade still open at bar 24 (6.0 hours) force-closes at bar 24 close.
    """
    n = len(c)
    H = cfg.max_hold_bars
    m = max(0, n - H - 1)
    if m == 0:
        empty = np.full(n, np.nan, dtype="float32")
        return empty, empty

    ep = o[1:m + 1].copy()
    valid_ep = (ep > 0.0) & (~np.isnan(ep)) & (~np.isnan(atr[:m]))
    ep_safe = np.where(valid_ep, ep, 1.0)

    atr_eff = np.clip(atr[:m], min_atr, 0.022)
    sl_dist = np.clip(cfg.sl_atr_mult * atr_eff, 0.0065, cfg.max_stop_pct)
    act_dist = np.maximum(cfg.trail_activate_atr_mult * atr_eff, 0.0072)
    trail_base = cfg.trail_giveback_atr_mult * atr_eff
    trail_tight = cfg.trail_tight_atr_mult * atr_eff
    big_run_dist = 3.6 * atr_eff

    alive = valid_ep.copy()
    stop_px = ep_safe * (1.0 - side * sl_dist)
    peak_px = ep_safe.copy()
    trailing_on = np.zeros(m, dtype=bool)
    exit_ret = np.zeros(m, dtype="float64")
    be_lock_px = ep_safe * (1.0 + side * (cfg.round_trip_cost * 1.25))

    for k in range(1, H + 1):
        # k=1 -> index 1..m+1 (exact entry bar i+1!)
        bo = o[k:m + k]
        bh = h[k:m + k]
        bl = l[k:m + k]

        if side == 1:
            hit_sl = alive & (bl <= stop_px)
            fill_px = np.minimum(bo, stop_px) if k > 1 else stop_px
        else:
            hit_sl = alive & (bh >= stop_px)
            fill_px = np.maximum(bo, stop_px) if k > 1 else stop_px

        if np.any(hit_sl):
            exit_ret[hit_sl] = side * (fill_px[hit_sl] - ep_safe[hit_sl]) / ep_safe[hit_sl]
            alive[hit_sl] = False

        if not np.any(alive):
            break

        if side == 1:
            peak_px = np.where(alive, np.maximum(peak_px, bh), peak_px)
        else:
            peak_px = np.where(alive, np.minimum(peak_px, bl), peak_px)

        mfe_pct = side * (peak_px - ep_safe) / ep_safe
        newly_active = alive & (~trailing_on) & (mfe_pct >= act_dist)
        if np.any(newly_active):
            trailing_on[newly_active] = True

        active_alive = alive & trailing_on
        if np.any(active_alive):
            cur_trail = np.where(mfe_pct >= big_run_dist, trail_tight, trail_base)
            if side == 1:
                cand_stop = np.maximum(be_lock_px, peak_px * (1.0 - cur_trail))
                stop_px = np.where(active_alive, np.maximum(stop_px, cand_stop), stop_px)
            else:
                cand_stop = np.minimum(be_lock_px, peak_px * (1.0 + cur_trail))
                stop_px = np.where(active_alive, np.minimum(stop_px, cand_stop), stop_px)

    if np.any(alive):
        bc_end = c[H:m + H]
        exit_ret[alive] = side * (bc_end[alive] - ep_safe[alive]) / ep_safe[alive]

    net_ret = exit_ret - cfg.round_trip_cost
    y_win = (net_ret > 0.0).astype("float32")

    y_out = np.full(n, np.nan, dtype="float32")
    r_out = np.full(n, np.nan, dtype="float32")
    y_out[:m] = np.where(valid_ep, y_win, np.nan)
    r_out[:m] = np.where(valid_ep, net_ret.astype("float32"), np.nan)
    return y_out, r_out


def attach_triple_barrier_labels(panel: pd.DataFrame, cfg: QuantConfig) -> pd.DataFrame:
    out_frames = []
    H = cfg.max_hold_bars

    for _, sub in panel.groupby("symbol", sort=False):
        sub = sub.sort_values("open_time").reset_index(drop=True).copy()
        o = sub["open"].values.astype("float64")
        h = sub["high"].values.astype("float64")
        l = sub["low"].values.astype("float64")
        c = sub["close"].values.astype("float64")
        atr = sub["atr_pct"].values.astype("float64")
        is_crypto = bool(sub["is_crypto"].iloc[0] > 0.5)
        min_atr = cfg.min_atr_crypto if is_crypto else cfg.min_atr_equity

        atr_eff = np.clip(atr, min_atr, 0.022)
        sub["sl_pct_plan"] = np.clip(cfg.sl_atr_mult * atr_eff, 0.0065, cfg.max_stop_pct).astype("float32")
        sub["act_pct_plan"] = np.maximum(cfg.trail_activate_atr_mult * atr_eff, 0.0072).astype("float32")
        sub["trail_pct_plan"] = (cfg.trail_giveback_atr_mult * atr_eff).astype("float32")

        # Smooth multi-horizon forward wave return (45m + 1h + 3h + 6h blend) for low-noise Sharpe regression
        n = len(c)
        m = max(0, n - H - 1)
        raw_wave = np.full(n, np.nan, dtype="float32")
        if m > 0:
            ep = np.where(o[1:m + 1] > 0, o[1:m + 1], 1.0)
            r_45m = (c[3:m + 3] - ep) / ep
            r_1h = (c[4:m + 4] - ep) / ep
            r_3h = (c[12:m + 12] - ep) / ep
            r_6h = (c[24:m + 24] - ep) / ep
            # Extra weight on 45m-1h rapid initial impulse + 3h-6h full wave follow-through!
            w_blend = 0.20 * r_45m + 0.20 * r_1h + 0.35 * r_3h + 0.25 * r_6h
            raw_wave[:m] = np.where(o[1:m + 1] > 0, w_blend, np.nan).astype("float32")
        sub["raw_wave_ret"] = raw_wave

        yl, rl = _simulate_vectorized_trailing_side(o, h, l, c, atr, +1, min_atr, cfg)
        ys, rs = _simulate_vectorized_trailing_side(o, h, l, c, atr, -1, min_atr, cfg)

        sub["y_long"] = yl
        sub["net_ret_long"] = rl
        sub["y_short"] = ys
        sub["net_ret_short"] = rs

        # Causal Tradable Filter:
        # 1) Exclude benchmarks (SPY/QQQ are feature anchors)
        # 2) Exclude dead weekend shadow books on US Equities
        # 3) Require sufficient ATR volatility so moves comfortably exceed 0.15% cost
        # 4) News/Earnings Crash Guard: block fading >2.6x abnormal volatility explosions!
        is_benchmark = (sub["asset_class"] == "Benchmark")
        vol_ok = (sub["atr_pct"] >= min_atr) & (sub["vol_regime_24h"] <= cfg.max_vol_regime_shock)
        session_ok = True if is_crypto else (sub["is_weekend_or_closed"] < 0.5)

        sub["is_tradable_event"] = (~is_benchmark) & vol_ok & session_ok
        out_frames.append(sub)

    res = pd.concat(out_frames, ignore_index=True)
    res = res.sort_values(["open_time", "symbol"]).reset_index(drop=True)

    # Cross-sectional demeaned wave Sharpe target within each exact timestamp & asset class
    med_wave = res.groupby(["open_time", "asset_class"], observed=True)["raw_wave_ret"].transform("median")
    atr_denom = np.clip(res["atr_pct"].values, 0.0040, 0.0300)
    res["cs_excess_z"] = np.clip((res["raw_wave_ret"] - med_wave) / atr_denom, -5.0, 5.0).astype("float32")
    res["raw_wave_z"] = np.clip(res["raw_wave_ret"] / atr_denom, -5.0, 5.0).astype("float32")
    return res
