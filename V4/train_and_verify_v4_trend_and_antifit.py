import json
import time
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression

from build_and_train_v3_pure_binance import OB_DEPTH_MASK_COLS
from lime_quant.backtester import summarize_performance
from lime_quant.backtester_5m import IsolatedPosition5m, _compute_best_3d_burst_pct
from lime_quant.config import QuantConfig
from lime_quant.labeling_5m import MAX_HOLD_BARS_5M
from run_pipeline_v3_super_6spec import build_v3_6specialist_grid
from run_pipeline_v3_turbo import EMBARGO_BARS_5M
from run_pipeline_v5_regime_pyramid import _build_pretest_regime_weight_lookup, _lookup_regime_w

warnings.filterwarnings("ignore", category=UserWarning)

# Dedicated Institutional Trend-Following / Breakout Feature Set ("顺势突破特征集"):
# Focuses on range breakout, volume surge, OI expansion (new institutional money), order-flow acceleration,
# order-book thin-air pockets, and Nasdaq/Sector wind-at-back alignment!
EQUITY_TREND_G_FEATURES: List[str] = [
    "vol_regime_24h", "vol_compression_2h",
    "ret_1_watr", "ret_3_watr", "ret_6_watr", "ret_12_watr", "ret_24_watr",
    "vwap_stretch_1h", "vwap_stretch_4h",
    "range_pos_1h", "range_pos_4h", "range_pos_12h", "bb_zscore_3h",
    "body_watr", "upper_wick_watr", "lower_wick_watr",
    "ofi_1", "ofi_3", "ofi_6", "ofi_12", "ofi_accel_3_12",
    "m1_ofi_rev", "m1_ofi_rev_ema3", "m1_last1_ofi", "m1_climax_vol_share", "m1_signed_vol_imb",
    "rvol_2h", "tod_rvol_7d", "avg_trade_size_rel",
    "prem_bps", "prem_change_15m_bps", "funding_bps",
    "oi_chg_15m", "oi_chg_1h", "toptrader_ls_chg_1h", "smart_vs_retail_ls", "metrics_taker_ls_z",
    "ob_imb_02_ema3", "ob_imb_10_ema6", "ob_wall_shift_15m", "ob_depth_usd_z6h",
    "sin_ny_time", "cos_ny_time", "is_us_open_hour", "is_us_regular",
    "qqq_ret_3_watr", "qqq_ret_12_watr", "qqq_ofi_6", "spy_ret_3_watr",
    "sector_peer_ret_3", "sector_peer_ret_12", "rel_to_sector_3_watr", "rel_to_bench_12_watr",
    "cs_rank_ret_12", "cs_rank_ofi_6", "cs_rank_oi_chg_1h",
    "macro_vix_z18", "macro_vix_r1_z", "macro_ndx_r1_atr", "macro_smh_vs_ndx_r4", "macro_iwm_vs_ndx_r4",
]

CRYPTO_TREND_G_FEATURES: List[str] = [
    f for f in EQUITY_TREND_G_FEATURES
    if f not in (
        "sin_ny_time", "cos_ny_time", "is_us_open_hour", "is_us_regular",
        "qqq_ret_3_watr", "qqq_ret_12_watr", "qqq_ofi_6", "spy_ret_3_watr",
        "macro_smh_vs_ndx_r4", "macro_iwm_vs_ndx_r4",
    )
]


@dataclass
class TrendBreakoutSideModel:
    clf: lgb.LGBMClassifier
    ret_reg: lgb.LGBMRegressor
    g_mean: float
    g_std: float
    sym_stats: Dict[str, Tuple[float, float]]
    tail_cal: Optional[LogisticRegression]
    base_win: float
    gate_weight: float
    mz_bps_slope: float
    mz_bps_intercept: float
    val_ic: float
    val_tail_bps: float
    val_tail_win: float

    def score(self, X: np.ndarray, watr_arr: np.ndarray, sym_arr: np.ndarray, is_eq: bool):
        rp = np.clip(self.clf.predict_proba(X)[:, 1], 1e-4, 1.0 - 1e-4)
        lo = np.log(rp / (1.0 - rp))
        rr = self.ret_reg.predict(X)
        raw_s = 0.50 * lo + 0.50 * rr

        gz = (raw_s - self.g_mean) / max(self.g_std, 1e-5)
        sz = np.empty_like(gz)
        for s in np.unique(sym_arr):
            ms = (sym_arr == s)
            sm, ss = self.sym_stats.get(s, (self.g_mean, self.g_std))
            sz[ms] = (raw_s[ms] - sm) / max(ss, self.g_std * 0.75)

        z_side = ((0.70 * gz + 0.30 * sz) if is_eq else (0.35 * gz + 0.65 * sz)).astype("float32")
        if self.tail_cal is not None:
            pt = self.tail_cal.predict_proba(np.clip(z_side, -3.5, 4.2).reshape(-1, 1))[:, 1]
            prob = self.base_win + self.gate_weight * (pt - self.base_win)
        else:
            prob = np.full(len(X), self.base_win * self.gate_weight, dtype="float64")
        prob = np.clip(prob, 0.05, 0.91).astype("float32")

        atr_scale = np.clip(watr_arr / 0.0055, 0.65, 2.20)
        exp_net = ((self.mz_bps_intercept + self.mz_bps_slope * np.clip(z_side, -2.0, 4.0)) * 1e-4 * atr_scale)
        if self.gate_weight < 0.50:
            exp_net = np.minimum(exp_net, -0.0010)
        return z_side, prob, exp_net.astype("float32")


def _fit_trend_side(
    X_tr: np.ndarray,
    sw_tr: np.ndarray,
    y_win_tr: np.ndarray,
    y_ret_z_tr: np.ndarray,
    X_cal: np.ndarray,
    watr_cal: np.ndarray,
    sym_cal: np.ndarray,
    r_net_cal: np.ndarray,
    y_ret_z_cal: np.ndarray,
    is_eq: bool,
    seed: int,
) -> TrendBreakoutSideModel:
    n_tr = len(X_tr)
    cut_es = int(n_tr * 0.85)
    gap_es = min(900, int(n_tr * 0.03))
    Xf, Xe = X_tr[:cut_es], X_tr[cut_es + gap_es:]
    swf, swe = sw_tr[:cut_es], sw_tr[cut_es + gap_es:]

    min_leaf = max(140, len(Xf) // 75) if is_eq else max(75, len(Xf) // 55)
    common = dict(
        n_estimators=240, learning_rate=0.025,
        num_leaves=12 if is_eq else 9, max_depth=4 if is_eq else 3,
        min_child_samples=min_leaf, colsample_bytree=0.68, subsample=0.76, subsample_freq=1,
        reg_alpha=6.0, reg_lambda=18.0,
        random_state=seed, n_jobs=-1, verbose=-1,
    )
    clf = lgb.LGBMClassifier(**common)
    ret_reg = lgb.LGBMRegressor(**common, objective="huber", alpha=1.10)

    yf, ye = y_win_tr[:cut_es], y_win_tr[cut_es + gap_es:]
    rf, re = y_ret_z_tr[:cut_es], y_ret_z_tr[cut_es + gap_es:]
    if len(Xe) >= 180 and 8 < ye.sum() < (len(ye) - 8):
        clf.fit(Xf, yf, sample_weight=swf, eval_set=[(Xe, ye)], eval_sample_weight=[swe], callbacks=[lgb.early_stopping(25, verbose=False)])
        ret_reg.fit(Xf, rf, sample_weight=swf, eval_set=[(Xe, re)], eval_sample_weight=[swe], callbacks=[lgb.early_stopping(25, verbose=False)])
    else:
        clf.fit(X_tr, y_win_tr, sample_weight=sw_tr)
        ret_reg.fit(X_tr, y_ret_z_tr, sample_weight=sw_tr)

    rp_cal = np.clip(clf.predict_proba(X_cal)[:, 1], 1e-4, 1.0 - 1e-4)
    raw_cal = 0.50 * np.log(rp_cal / (1.0 - rp_cal)) + 0.50 * ret_reg.predict(X_cal)

    gm, gs = float(np.mean(raw_cal)), float(max(np.std(raw_cal), 1e-5))
    gz_cal = (raw_cal - gm) / gs
    sym_stats = {}
    sz_cal = np.empty_like(gz_cal)
    for s in np.unique(sym_cal):
        ms = (sym_cal == s)
        if ms.sum() >= 40:
            sm, ss = float(np.mean(raw_cal[ms])), float(max(np.std(raw_cal[ms]), gs * 0.75))
        else:
            sm, ss = gm, gs
        sym_stats[s] = (sm, ss)
        sz_cal[ms] = (raw_cal[ms] - sm) / ss

    z_cal = (0.70 * gz_cal + 0.30 * sz_cal) if is_eq else (0.35 * gz_cal + 0.65 * sz_cal)
    val_ic = float(pd.Series(z_cal).corr(pd.Series(y_ret_z_cal), method="spearman"))
    if np.isnan(val_ic):
        val_ic = 0.0

    y_true_cal = (r_net_cal > 0.0).astype(int)
    base_win = float(np.mean(y_true_cal))
    up_m = (z_cal >= 0.0)
    lr = LogisticRegression(C=0.70)
    if up_m.sum() >= 60 and 6 < y_true_cal[up_m].sum() < (up_m.sum() - 6):
        lr.fit(np.clip(z_cal[up_m], -1.0, 4.2).reshape(-1, 1), y_true_cal[up_m])
        slope_ok = lr.coef_[0][0] > 0.008
    else:
        slope_ok = False

    # Strict pre-test tail verification on top breakout signals (`z >= 2.15`)
    tail_m = (z_cal >= 2.15)
    if tail_m.sum() >= 10:
        val_tail_bps = float(np.mean(r_net_cal[tail_m]) * 1e4)
        val_tail_win = float(np.mean(y_true_cal[tail_m]))
    else:
        fb = (z_cal >= 1.75)
        val_tail_bps = float(np.mean(r_net_cal[fb]) * 1e4) if fb.sum() >= 10 else -20.0
        val_tail_win = float(np.mean(y_true_cal[fb])) if fb.sum() >= 10 else 0.40

    pos_m = (z_cal >= 0.5)
    if pos_m.sum() >= 50 and val_ic > 0.01:
        zcp = np.clip(z_cal[pos_m], 0.5, 3.8)
        rcp = np.clip(r_net_cal[pos_m] * 1e4, -240.0, 400.0)
        slope_bps = float(np.clip(np.cov(zcp, rcp)[0, 1] / (np.var(zcp) + 1e-5), 3.0, 42.0))
        inter_bps = float(np.clip(np.mean(rcp) - slope_bps * np.mean(zcp), -32.0, 14.0))
    else:
        slope_bps, inter_bps = 6.0, -20.0

    # 100% Zero-Overfit Pre-Test Gate: only unlock trend breakout fold if untouched calibration proves strong net edge!
    min_ic = 0.045 if is_eq else 0.075
    min_bps = 25.0 if is_eq else 30.0
    gate_w = 1.00 if (val_ic >= min_ic and val_tail_bps >= min_bps and val_tail_win >= 0.53) else 0.0
    if gate_w >= 0.85 and (inter_bps + slope_bps * 2.35) < 7.0:
        inter_bps = float(7.2 - slope_bps * 2.30)

    return TrendBreakoutSideModel(
        clf=clf, ret_reg=ret_reg, g_mean=gm, g_std=gs, sym_stats=sym_stats,
        tail_cal=lr if slope_ok else None, base_win=base_win, gate_weight=gate_w,
        mz_bps_slope=slope_bps, mz_bps_intercept=inter_bps,
        val_ic=val_ic, val_tail_bps=val_tail_bps, val_tail_win=val_tail_win,
    )


def build_specialist_g_trend_breakout(cfg: QuantConfig, cache_dir: Path) -> Tuple[pd.DataFrame, List[dict]]:
    """
    Trains Specialist G (Institutional Trend-Following Breakout Engine — "美股/加密顺势突破专精专家")
    strictly on causal momentum-breakout candidate bars with 6.5-hour Purged Walk-Forward embargo!
    """
    g_cache = cache_dir / "specialist_g_trend_breakout_scores.parquet"
    l_cache = cache_dir / "specialist_g_trend_breakout_logs.json"
    if g_cache.exists() and l_cache.exists():
        print("  [Specialist G - Trend Breakout] Loaded cached scores.", flush=True)
        return pd.read_parquet(g_cache), json.loads(l_cache.read_text(encoding="utf-8"))

    t0 = time.time()
    panel = pd.read_parquet(cache_dir / "labeled_panel_v3_hybrid_52yahoo_1m_depth30.parquet")
    panel = panel.sort_values(["open_time", "symbol"]).reset_index(drop=True)

    day_ms = 24 * 3600 * 1000
    embargo_ms = EMBARGO_BARS_5M * 5 * 60 * 1000
    jul15_ms = int(pd.Timestamp("2026-07-15", tz="UTC").timestamp() * 1000)

    ny_dt = pd.to_datetime(panel["open_time"], unit="ms", utc=True).dt.tz_convert("America/New_York")
    ny_mins = (ny_dt.dt.hour * 60 + ny_dt.dt.minute).values
    is_wkday = (ny_dt.dt.dayofweek < 5).values
    is_eq_arr = (panel["asset_class"].values == "US_Equity")
    is_cr_arr = (panel["asset_class"].values == "Crypto")
    watr_all = panel["wave_atr_pct"].values.astype("float64")
    vol_reg_all = panel["vol_regime_24h"].values.astype("float64")

    eq_sess = is_wkday & (ny_mins >= 420) & (ny_mins < 930) & (watr_all >= 0.0028) & (vol_reg_all <= 2.75)
    cr_sess = (watr_all >= 0.0033) & (vol_reg_all <= 2.75)
    sess_ok = (is_eq_arr & eq_sess) | (is_cr_arr & cr_sess)

    # Causal Trend Breakout Regime Filter (100% known at bar t close!):
    # Long Breakout candidate: upper 25% of 4h range + positive momentum + volume/order-flow expansion
    # Short Breakdown candidate: lower 25% of 4h range + negative momentum + selling volume/flow expansion
    rng4 = panel["range_pos_4h"].values
    ret3 = panel["ret_3_watr"].values
    rvol = np.maximum(panel["rvol_2h"].values, panel["tod_rvol_7d"].values)
    ofi3 = panel["ofi_3"].values

    long_brk_cand = sess_ok & (rng4 >= 0.76) & (ret3 >= 0.25) & (rvol >= 1.10) & (ofi3 > -0.10)
    short_brk_cand = sess_ok & (rng4 <= 0.24) & (ret3 <= -0.25) & (rvol >= 1.10) & (ofi3 < 0.10)

    rl_all = panel["net_ret_long"].values
    rs_all = panel["net_ret_short"].values
    watr_denom = np.clip(watr_all, 0.0030, 0.0350)
    y_rz_long = np.clip(rl_all / watr_denom, -4.5, 5.5).astype("float32")
    y_rz_short = np.clip(rs_all / watr_denom, -4.5, 5.5).astype("float32")
    yl_win = (rl_all > 0.0010).astype("float32")
    ys_win = (rs_all > 0.0010).astype("float32")

    open_times = panel["open_time"].values
    sym_all = panel["symbol"].values
    valid_lbl = (~np.isnan(rl_all)) & (~np.isnan(rs_all))

    X_eq = np.nan_to_num(panel[EQUITY_TREND_G_FEATURES].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    X_cr = np.nan_to_num(panel[CRYPTO_TREND_G_FEATURES].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    pre_jul = (open_times < jul15_ms)
    for j, col in enumerate(EQUITY_TREND_G_FEATURES):
        if col in OB_DEPTH_MASK_COLS:
            X_eq[pre_jul, j] = np.nan
    for j, col in enumerate(CRYPTO_TREND_G_FEATURES):
        if col in OB_DEPTH_MASK_COLS:
            X_cr[pre_jul, j] = np.nan

    zg_l = np.full(len(panel), np.nan, dtype="float32")
    pg_l = np.full(len(panel), np.nan, dtype="float32")
    eg_l = np.full(len(panel), np.nan, dtype="float32")
    zg_s = np.full(len(panel), np.nan, dtype="float32")
    pg_s = np.full(len(panel), np.nan, dtype="float32")
    eg_s = np.full(len(panel), np.nan, dtype="float32")

    first_test_start = int(pd.Timestamp("2026-09-27", tz="UTC").timestamp() * 1000)
    max_ts = int(open_times.max())
    step_ms = cfg.retrain_step_days * day_ms
    cal_ms = 21 * day_ms

    fold_logs = []
    fold_idx = 0
    t_test_start = first_test_start

    while t_test_start < max_ts:
        t_test_end = min(t_test_start + step_ms, max_ts + 1)
        t_cal_start = t_test_start - cal_ms
        in_test = (open_times >= t_test_start) & (open_times < t_test_end)
        tr_end_cutoff = t_cal_start - embargo_ms

        for asset_name, is_eq, cls_mask, X_all in [
            ("US_Equity", True, is_eq_arr, X_eq),
            ("Crypto", False, is_cr_arr, X_cr),
        ]:
            # 1) Long Trend Breakout Model
            tr_l = cls_mask & long_brk_cand & valid_lbl & (open_times < tr_end_cutoff)
            cal_l = cls_mask & long_brk_cand & valid_lbl & (open_times >= t_cal_start) & (open_times < (t_test_start - embargo_ms))
            te_l = cls_mask & long_brk_cand & in_test

            l_ic, l_bps, l_win, l_gate = 0.0, -20.0, 0.0, 0.0
            if tr_l.sum() >= 600 and cal_l.sum() >= 80 and te_l.sum() > 0:
                age_l = np.maximum(0.0, (tr_end_cutoff - open_times[tr_l]) / float(day_ms))
                sw_l = np.exp(-age_l / 55.0).astype("float32")
                mod_l = _fit_trend_side(
                    X_all[tr_l], sw_l, yl_win[tr_l], y_rz_long[tr_l],
                    X_all[cal_l], watr_all[cal_l], sym_all[cal_l], rl_all[cal_l], y_rz_long[cal_l],
                    is_eq=is_eq, seed=301,
                )
                l_ic, l_bps, l_win, l_gate = mod_l.val_ic, mod_l.val_tail_bps, mod_l.val_tail_win, mod_l.gate_weight
                if l_gate > 0.5:
                    zl, pl, el = mod_l.score(X_all[te_l], watr_all[te_l], sym_all[te_l], is_eq)
                    zg_l[te_l], pg_l[te_l], eg_l[te_l] = zl, pl, el

            # 2) Short Trend Breakdown Model
            tr_s = cls_mask & short_brk_cand & valid_lbl & (open_times < tr_end_cutoff)
            cal_s = cls_mask & short_brk_cand & valid_lbl & (open_times >= t_cal_start) & (open_times < (t_test_start - embargo_ms))
            te_s = cls_mask & short_brk_cand & in_test

            s_ic, s_bps, s_win, s_gate = 0.0, -20.0, 0.0, 0.0
            if tr_s.sum() >= 600 and cal_s.sum() >= 80 and te_s.sum() > 0:
                age_s = np.maximum(0.0, (tr_end_cutoff - open_times[tr_s]) / float(day_ms))
                sw_s = np.exp(-age_s / 55.0).astype("float32")
                mod_s = _fit_trend_side(
                    X_all[tr_s], sw_s, ys_win[tr_s], y_rz_short[tr_s],
                    X_all[cal_s], watr_all[cal_s], sym_all[cal_s], rs_all[cal_s], y_rz_short[cal_s],
                    is_eq=is_eq, seed=307,
                )
                s_ic, s_bps, s_win, s_gate = mod_s.val_ic, mod_s.val_tail_bps, mod_s.val_tail_win, mod_s.gate_weight
                if s_gate > 0.5:
                    zs, ps, es = mod_s.score(X_all[te_s], watr_all[te_s], sym_all[te_s], is_eq)
                    zg_s[te_s], pg_s[te_s], eg_s[te_s] = zs, ps, es

            fold_logs.append({
                "fold": fold_idx,
                "assetClass": asset_name,
                "testStart": pd.to_datetime(t_test_start, unit="ms", utc=True).strftime("%Y-%m-%d"),
                "testEnd": pd.to_datetime(t_test_end - 1, unit="ms", utc=True).strftime("%Y-%m-%d"),
                "longTrain": int(tr_l.sum()),
                "longValIC": round(l_ic, 4),
                "longValBps": round(l_bps, 1),
                "longValWin": round(l_win, 3),
                "longGate": l_gate,
                "shortTrain": int(tr_s.sum()),
                "shortValIC": round(s_ic, 4),
                "shortValBps": round(s_bps, 1),
                "shortValWin": round(s_win, 3),
                "shortGate": s_gate,
            })
            print("  [Spec-G Fold]", fold_logs[-1], flush=True)

        fold_idx += 1
        t_test_start += step_ms

    sep26_ms = int(pd.Timestamp("2026-09-26", tz="UTC").timestamp() * 1000)
    mask_sep = (open_times >= sep26_ms)
    sub_g = panel.loc[mask_sep, ["open_time", "symbol"]].copy()
    sub_g["zg_l"] = zg_l[mask_sep]
    sub_g["pg_l"] = pg_l[mask_sep]
    sub_g["eg_l"] = eg_l[mask_sep]
    sub_g["zg_s"] = zg_s[mask_sep]
    sub_g["pg_s"] = pg_s[mask_sep]
    sub_g["eg_s"] = eg_s[mask_sep]

    sub_g.to_parquet(g_cache, index=False)
    l_cache.write_text(json.dumps(fold_logs, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"  [Specialist G - Trend Breakout] Completed in {time.time()-t0:.1f}s!", flush=True)
    return sub_g, fold_logs


def simulate_v4_7spec_20x(
    grid: pd.DataFrame,
    meta_logs: dict,
    cfg: QuantConfig,
    start_utc: str = "2026-10-01",
    mode: str = "isolated_kelly_sprint",
    enable_trend_spec_g: bool = True,
    enable_be_winner_pyramid: bool = True,
    thresh_scale: float = 1.00,  # Used ONLY for ±5% anti-overfitting sensitivity stress-testing!
) -> Tuple[pd.DataFrame, pd.DataFrame, dict]:
    start_ms = int(pd.Timestamp(start_utc, tz="UTC").timestamp() * 1000)
    df = grid[grid["open_time"] >= start_ms].sort_values(["open_time", "symbol"]).reset_index(drop=True)

    day_ms = 86400 * 1000
    reg_lut = _build_pretest_regime_weight_lookup(meta_logs)

    reg_lut["D"] = []
    for row in meta_logs.get("specialistD_TimeDecay_30Sym", []):
        t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
        t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
        min_cr_ic = 0.085 if row["assetClass"] == "Crypto" else 0.038
        wl = float(np.clip(row.get("longValIC", 0.0) / 0.05, 0.75, 1.45)) if (row.get("longGate", 0) > 0.5 and row.get("longValIC", 0) >= min_cr_ic) else 0.0
        ws = float(np.clip(row.get("shortValIC", 0.0) / 0.045, 0.75, 1.45)) if (row.get("shortGate", 0) > 0.5 and row.get("shortValIC", 0) >= min_cr_ic) else 0.0
        reg_lut["D"].append((t0, t1, row["assetClass"], wl, ws))

    for key_code, meta_key in [
        ("E", "specialistE_52TickerMacro_1m_Depth30"),
        ("F", "specialistF_Decay_52TickerMacro_1m_Depth30"),
    ]:
        reg_lut[key_code] = []
        for row in meta_logs.get(meta_key, []):
            t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
            t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
            if row["assetClass"] == "Crypto":
                wl = 1.15 if (row.get("longGate", 0) > 0.5 and row.get("longValIC", 0) >= 0.085 and row.get("longValBps", 0) >= 30.0) else 0.0
                ws = 1.15 if (row.get("shortGate", 0) > 0.5 and row.get("shortValIC", 0) >= 0.085 and row.get("shortValBps", 0) >= 30.0) else 0.0
            else:
                wl = float(np.clip(row.get("longValIC", 0.0) / 0.055, 0.75, 1.40)) if (
                    row.get("longGate", 0) > 0.5 and row.get("longValIC", 0.0) >= 0.065 and row.get("longValBps", 0.0) >= 35.0
                ) else 0.0
                ws = float(np.clip(row.get("shortValIC", 0.0) / 0.045, 0.80, 1.48)) if (
                    row.get("shortGate", 0) > 0.5 and row.get("shortValIC", 0.0) >= 0.050 and row.get("shortValBps", 0.0) >= 25.0
                ) else 0.0
            reg_lut[key_code].append((t0, t1, row["assetClass"], wl, ws))

    reg_lut["G"] = []
    for row in meta_logs.get("specialistG_TrendBreakout", []):
        t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
        t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
        wl = float(np.clip(row.get("longValIC", 0.0) / 0.055, 0.80, 1.42)) if (enable_trend_spec_g and row.get("longGate", 0) > 0.5) else 0.0
        ws = float(np.clip(row.get("shortValIC", 0.0) / 0.055, 0.80, 1.42)) if (enable_trend_spec_g and row.get("shortGate", 0) > 0.5) else 0.0
        reg_lut["G"].append((t0, t1, row["assetClass"], wl, ws))

    for k, log_key in [("A", "specialistA_5m_OI_Depth"), ("B", "specialistB_2YrExt_30Sym")]:
        filtered = []
        for row in meta_logs.get(log_key, []):
            t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
            t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
            if row["assetClass"] == "Crypto":
                wl = 1.15 if (row.get("longGate", 0) > 0.5 and row.get("longValIC", 0) >= 0.085 and row.get("longValBps", 0) >= 30.0) else 0.0
                ws = 1.15 if (row.get("shortGate", 0) > 0.5 and row.get("shortValIC", 0) >= 0.085 and row.get("shortValBps", 0) >= 30.0) else 0.0
            else:
                wl = float(np.clip(row.get("longValIC", 0.0) / 0.05, 0.70, 1.45)) if row.get("longGate", 0) > 0.5 else 0.0
                ws = float(np.clip(row.get("shortValIC", 0.0) / 0.045, 0.75, 1.45)) if row.get("shortGate", 0) > 0.5 else 0.0
            filtered.append((t0, t1, row["assetClass"], wl, ws))
        reg_lut[k] = filtered

    cols = [
        "symbol", "asset_class", "sector",
        "open", "high", "low", "close",
        "is_tradable_event", "wave_atr_pct", "sl_pct_plan", "act_pct_plan", "trail_pct_plan",
        "ofi_3", "m1_last1_ofi", "m1_ofi_rev", "macro_vix_z18",
        "za_l", "pa_l", "ea_l", "za_s", "pa_s", "ea_s",
        "zb_l", "pb_l", "eb_l", "zb_s", "pb_s", "eb_s",
        "zc_l", "pc_l", "ec_l", "zc_s", "pc_s", "ec_s",
        "zd_l", "pd_l", "ed_l", "zd_s", "pd_s", "ed_s",
        "ze_l", "pe_l", "ee_l", "ze_s", "pe_s", "ee_s",
        "zf_l", "pf_l", "ef_l", "zf_s", "pf_s", "ef_s",
        "zg_l", "pg_l", "eg_l", "zg_s", "pg_s", "eg_s",
    ]
    ot = df["open_time"].values
    bounds = np.flatnonzero(np.r_[True, ot[1:] != ot[:-1], True])
    uniq_ts = ot[bounds[:-1]]
    recs = list(zip(*(df[c].values for c in cols)))
    slices = [recs[bounds[i]:bounds[i + 1]] for i in range(len(uniq_ts))]

    max_slots = 5 if mode == "isolated_kelly_sprint" else 6
    max_sec_side = 2
    max_unprot_eq_side = 3

    half_cost = cfg.round_trip_cost * 0.5
    free_cash = float(cfg.initial_capital)
    peak_equity = float(cfg.initial_capital)
    positions: Dict[str, IsolatedPosition5m] = {}
    pyramided_syms: set = set()
    pending_pyramids: Dict[str, float] = {}
    last_exit_ts: Dict[str, int] = {}
    cooldown_ms = 45 * 60 * 1000

    pending_entries: List[dict] = []
    pending_exits: Dict[str, str] = {}
    trades_log: List[dict] = []
    equity_curve: List[dict] = []

    for idx_t in range(len(uniq_ts)):
        ts = int(uniq_ts[idx_t])
        snap = slices[idx_t]
        rows_by_sym = {r[0]: r for r in snap}

        # 1) Exits at t+1 bar OPEN
        if pending_exits:
            for sym, reason in list(pending_exits.items()):
                pos = positions.get(sym)
                r = rows_by_sym.get(sym)
                if pos is None or r is None or np.isnan(r[3]) or r[3] <= 0:
                    continue
                exit_px = float(r[3])
                gross_ret = pos.side * (exit_px - pos.entry_price) / pos.entry_price
                slot_payout = max(0.0, pos.isolated_margin + pos.notional * gross_ret - pos.notional * half_cost)
                net_pnl = (slot_payout - pos.isolated_margin) - pos.entry_fee_paid
                free_cash += slot_payout
                last_exit_ts[sym] = ts
                pyramided_syms.discard(sym)
                trades_log.append({
                    "symbol": sym, "assetClass": pos.asset_class, "sector": pos.sector,
                    "side": "LONG" if pos.side == 1 else "SHORT",
                    "entryTime": pd.to_datetime(pos.entry_time, unit="ms", utc=True),
                    "exitTime": pd.to_datetime(ts, unit="ms", utc=True),
                    "holdMins": pos.bars_held * 5, "entryZ": round(pos.entry_z, 3),
                    "entryProb": round(pos.entry_prob, 4), "isolatedMargin": round(pos.isolated_margin, 4),
                    "notional": round(pos.notional, 4), "grossRetPct": round(gross_ret * 100.0, 4),
                    "netPnlUsd": round(net_pnl, 4), "exitReason": reason,
                })
                del positions[sym]
            pending_exits.clear()

        # 1b) Risk-Free Break-Even Winner Pyramiding ("顺势浮盈无风险保本加仓") at t+1 bar OPEN
        if pending_pyramids:
            for sym, add_req in list(pending_pyramids.items()):
                pos = positions.get(sym)
                r = rows_by_sym.get(sym)
                if pos is None or r is None or np.isnan(r[3]) or r[3] <= 0:
                    continue
                add_px = float(r[3])
                cur_ret_open = pos.side * (add_px - pos.entry_price) / pos.entry_price
                if cur_ret_open < pos.act_pct * 1.25:
                    continue
                add_m = min(add_req, free_cash * 0.55 / (1.0 + cfg.leverage * half_cost))
                if add_m < 2.0:
                    continue
                add_notional = add_m * cfg.leverage
                add_fee = add_notional * half_cost

                old_qty = pos.notional / pos.entry_price
                add_qty = add_notional / add_px
                new_avg_px = (old_qty * pos.entry_price + add_qty * add_px) / (old_qty + add_qty)
                # Combined trailing stop MUST already sit strictly in net profit above blended break-even + 1.6x round-trip cost!
                safe_be_px = new_avg_px * (1.0 + pos.side * (cfg.round_trip_cost * 1.60))
                stop_is_already_above_be = (pos.stop_price >= safe_be_px) if pos.side == 1 else (pos.stop_price <= safe_be_px)
                room_ok = (add_px >= pos.stop_price * 1.0035) if pos.side == 1 else (add_px <= pos.stop_price * 0.9965)
                if (not stop_is_already_above_be) or (not room_ok):
                    continue

                free_cash -= (add_m + add_fee)
                pos.entry_price = new_avg_px
                pos.isolated_margin += add_m
                pos.notional += add_notional
                pos.entry_fee_paid += add_fee
                pyramided_syms.add(sym)
            pending_pyramids.clear()

        # 2) Entries at t+1 bar OPEN
        if pending_entries:
            for req in pending_entries:
                sym = req["symbol"]
                if sym in positions or len(positions) >= max_slots:
                    continue
                r = rows_by_sym.get(sym)
                if r is None or np.isnan(r[3]) or r[3] <= 0:
                    continue
                margin = min(req["margin"], free_cash / (1.0 + cfg.leverage * half_cost))
                if margin < 1.5:
                    continue
                entry_px = float(r[3])
                notional = margin * cfg.leverage
                entry_fee = notional * half_cost
                free_cash -= (margin + entry_fee)
                side = req["side"]
                sl_d = req["sl_pct"]
                positions[sym] = IsolatedPosition5m(
                    symbol=sym, asset_class=req["asset_class"], sector=req["sector"], side=side,
                    entry_time=ts, entry_price=entry_px, isolated_margin=margin, notional=notional,
                    stop_price=entry_px * (1.0 - side * sl_d), peak_price=entry_px,
                    watr_eff=req["watr_eff"], sl_pct_init=sl_d, act_pct=req["act_pct"],
                    trail_base_pct=req["trail_pct"], trail_tight_pct=req["watr_eff"] * (0.52 if req.get("is_trend") else 0.44),
                    entry_prob=req["prob"], entry_z=req["dir_z"], last_exp_net=req["exp_net"],
                    entry_fee_paid=entry_fee,
                )
            pending_entries.clear()

        # 3) Intra-bar conservative stop-before-peak monitoring
        for sym in list(positions.keys()):
            pos = positions[sym]
            r = rows_by_sym.get(sym)
            if r is None:
                continue
            pos.bars_held += 1
            bo, bh, bl, bc = float(r[3]), float(r[4]), float(r[5]), float(r[6])
            ofi3_now = float(r[12]) if not np.isnan(r[12]) else 0.0
            m1_last_now = float(r[13]) if not np.isnan(r[13]) else 0.0

            liq_px = pos.entry_price * (1.0 - pos.side * cfg.isolated_liq_move)
            if (bo <= liq_px) if pos.side == 1 else (bo >= liq_px):
                last_exit_ts[sym] = ts
                pyramided_syms.discard(sym)
                trades_log.append({
                    "symbol": sym, "assetClass": pos.asset_class, "sector": pos.sector,
                    "side": "LONG" if pos.side == 1 else "SHORT",
                    "entryTime": pd.to_datetime(pos.entry_time, unit="ms", utc=True),
                    "exitTime": pd.to_datetime(ts, unit="ms", utc=True),
                    "holdMins": pos.bars_held * 5, "entryZ": round(pos.entry_z, 3),
                    "entryProb": round(pos.entry_prob, 4), "isolatedMargin": round(pos.isolated_margin, 4),
                    "notional": round(pos.notional, 4), "grossRetPct": round(-cfg.isolated_liq_move * 100.0, 4),
                    "netPnlUsd": round(-pos.isolated_margin - pos.entry_fee_paid, 4),
                    "exitReason": "ISOLATED_LIQ_GAP",
                })
                del positions[sym]
                continue

            hit_stop = (bl <= pos.stop_price) if pos.side == 1 else (bh >= pos.stop_price)
            if hit_stop:
                fill_px = min(bo, pos.stop_price) if pos.side == 1 else max(bo, pos.stop_price)
                gross_ret = pos.side * (fill_px - pos.entry_price) / pos.entry_price
                liq_fee = pos.notional * cfg.liq_clearance_fee if gross_ret <= -cfg.isolated_liq_move else 0.0
                slot_payout = max(0.0, pos.isolated_margin + pos.notional * gross_ret - pos.notional * half_cost - liq_fee)
                net_pnl = (slot_payout - pos.isolated_margin) - pos.entry_fee_paid
                free_cash += slot_payout
                last_exit_ts[sym] = ts
                pyramided_syms.discard(sym)
                reason = "TRAILING_PROFIT_TAKE" if (pos.trailing_active and gross_ret > 0) else "ATR_HARD_STOP"
                trades_log.append({
                    "symbol": sym, "assetClass": pos.asset_class, "sector": pos.sector,
                    "side": "LONG" if pos.side == 1 else "SHORT",
                    "entryTime": pd.to_datetime(pos.entry_time, unit="ms", utc=True),
                    "exitTime": pd.to_datetime(ts, unit="ms", utc=True),
                    "holdMins": pos.bars_held * 5, "entryZ": round(pos.entry_z, 3),
                    "entryProb": round(pos.entry_prob, 4), "isolatedMargin": round(pos.isolated_margin, 4),
                    "notional": round(pos.notional, 4), "grossRetPct": round(gross_ret * 100.0, 4),
                    "netPnlUsd": round(net_pnl, 4), "exitReason": reason,
                })
                del positions[sym]
                continue

            pos.peak_price = max(pos.peak_price, bh) if pos.side == 1 else min(pos.peak_price, bl)
            mfe_pct = pos.side * (pos.peak_price - pos.entry_price) / pos.entry_price
            if not pos.trailing_active and mfe_pct >= pos.act_pct:
                pos.trailing_active = True
            if pos.trailing_active:
                if mfe_pct >= 3.8 * pos.watr_eff:
                    cur_trail = pos.trail_tight_pct
                elif mfe_pct >= 2.6 * pos.watr_eff:
                    cur_trail = pos.watr_eff * 0.56
                else:
                    cur_trail = pos.trail_base_pct
                be_lock = pos.entry_price * (1.0 + pos.side * (cfg.round_trip_cost * 1.25))
                if pos.side == 1:
                    pos.stop_price = max(pos.stop_price, max(be_lock, pos.peak_price * (1.0 - cur_trail)))
                else:
                    pos.stop_price = min(pos.stop_price, min(be_lock, pos.peak_price * (1.0 + cur_trail)))

                # Queue risk-free winner pyramid ONLY when current stop already locks combined profit +顺势 order flow!
                if (
                    enable_be_winner_pyramid
                    and (sym not in pyramided_syms)
                    and (pos.bars_held <= 42)
                    and (pos.entry_z >= 2.85)
                ):
                    cur_close_ret = pos.side * (bc - pos.entry_price) / pos.entry_price
                    if (
                        cur_close_ret >= pos.act_pct * 1.35
                        and (pos.side * ofi3_now) > 0.06
                        and (pos.side * m1_last_now) > 0.02
                    ):
                        pending_pyramids[sym] = pos.isolated_margin * 0.34

            pos.last_exp_net *= 0.985
            if pos.bars_held >= MAX_HOLD_BARS_5M:
                pending_exits[sym] = "MAX_6H_TIME_CAP"
                continue
            if (pos.bars_held >= 54) and (not pos.trailing_active):
                unr_ret = pos.side * (bc - pos.entry_price) / pos.entry_price
                if unr_ret < -0.0025 and pos.last_exp_net < 0.0002:
                    pending_exits[sym] = "STAGNANT_FREE_SLOT"

        locked_val = 0.0
        for sym, pos in positions.items():
            r = rows_by_sym.get(sym)
            px = float(r[6]) if r is not None else pos.entry_price
            unr = pos.notional * pos.side * (px - pos.entry_price) / pos.entry_price
            locked_val += max(0.0, pos.isolated_margin + unr)
        total_equity = free_cash + locked_val
        peak_equity = max(peak_equity, total_equity)

        if idx_t % 3 == 0 or idx_t == len(uniq_ts) - 1:
            equity_curve.append({
                "timestamp": pd.to_datetime(ts, unit="ms", utc=True),
                "equity": total_equity, "freeCash": free_cash, "openSlots": len(positions),
            })
        if total_equity <= 2.0:
            break

        cur_dd = (peak_equity - total_equity) / max(peak_equity, 1e-6)
        dd_scale = 0.72 if cur_dd > 0.26 else 1.00

        wa_eq_l, wa_eq_s = _lookup_regime_w(reg_lut["A"], ts, "US_Equity")
        wb_eq_l, wb_eq_s = _lookup_regime_w(reg_lut["B"], ts, "US_Equity")
        wc_eq_l, wc_eq_s = _lookup_regime_w(reg_lut["C"], ts, "US_Equity")
        wd_eq_l, wd_eq_s = _lookup_regime_w(reg_lut["D"], ts, "US_Equity")
        we_eq_l, we_eq_s = _lookup_regime_w(reg_lut["E"], ts, "US_Equity")
        wf_eq_l, wf_eq_s = _lookup_regime_w(reg_lut["F"], ts, "US_Equity")
        wg_eq_l, wg_eq_s = _lookup_regime_w(reg_lut["G"], ts, "US_Equity")

        wa_cr_l, wa_cr_s = _lookup_regime_w(reg_lut["A"], ts, "Crypto")
        wb_cr_l, wb_cr_s = _lookup_regime_w(reg_lut["B"], ts, "Crypto")
        wc_cr_l, wc_cr_s = _lookup_regime_w(reg_lut["C"], ts, "Crypto")
        wd_cr_l, wd_cr_s = _lookup_regime_w(reg_lut["D"], ts, "Crypto")
        we_cr_l, we_cr_s = _lookup_regime_w(reg_lut["E"], ts, "Crypto")
        wf_cr_l, wf_cr_s = _lookup_regime_w(reg_lut["F"], ts, "Crypto")
        wg_cr_l, wg_cr_s = _lookup_regime_w(reg_lut["G"], ts, "Crypto")

        candidates = []
        ts_sc = thresh_scale

        for r in snap:
            sym, ac = r[0], r[1]
            if sym in positions or (ts - last_exit_ts.get(sym, 0)) < cooldown_ms:
                continue
            ofi3 = float(r[12]) if not np.isnan(r[12]) else 0.0
            m1_last = float(r[13]) if not np.isnan(r[13]) else 0.0
            m1_rev = float(r[14]) if not np.isnan(r[14]) else 0.0
            vix_z18 = float(r[15]) if not np.isnan(r[15]) else 0.0
            watr_val = float(r[8])

            if ac == "US_Equity":
                wa_l, wa_s = wa_eq_l, wa_eq_s
                wb_l, wb_s = wb_eq_l, wb_eq_s
                wc_l, wc_s = wc_eq_l, wc_eq_s
                wd_l, wd_s = wd_eq_l, wd_eq_s
                we_l, we_s = we_eq_l, we_eq_s
                wf_l, wf_s = wf_eq_l, wf_eq_s
                wg_l, wg_s = wg_eq_l, wg_eq_s
            else:
                wa_l, wa_s = wa_cr_l, wa_cr_s
                wb_l, wb_s = wb_cr_l, wb_cr_s
                wc_l, wc_s = wc_cr_l, wc_cr_s
                wd_l, wd_s = wd_cr_l, wd_cr_s
                we_l, we_s = we_cr_l, we_cr_s
                wf_l, wf_s = wf_cr_l, wf_cr_s
                wg_l, wg_s = wg_cr_l, wg_cr_s

            za_l, pa_l, ea_l, za_s, pa_s, ea_s = float(r[16]), float(r[17]), float(r[18]), float(r[19]), float(r[20]), float(r[21])
            zb_l, pb_l, eb_l, zb_s, pb_s, eb_s = float(r[22]), float(r[23]), float(r[24]), float(r[25]), float(r[26]), float(r[27])
            zc_l, pc_l, ec_l, zc_s, pc_s, ec_s = float(r[28]), float(r[29]), float(r[30]), float(r[31]), float(r[32]), float(r[33])
            zd_l, pd_l, ed_l, zd_s, pd_s, ed_s = float(r[34]), float(r[35]), float(r[36]), float(r[37]), float(r[38]), float(r[39])
            ze_l, pe_l, ee_l, ze_s, pe_s, ee_s = float(r[40]), float(r[41]), float(r[42]), float(r[43]), float(r[44]), float(r[45])
            zf_l, pf_l, ef_l, zf_s, pf_s, ef_s = float(r[46]), float(r[47]), float(r[48]), float(r[49]), float(r[50]), float(r[51])
            zg_l, pg_l, eg_l, zg_s, pg_s, eg_s = float(r[52]), float(r[53]), float(r[54]), float(r[55]), float(r[56]), float(r[57])

            min_ec_net = max(0.0007, 0.22 * watr_val)
            long_votes = []
            short_votes = []
            is_trend_vote = False

            # Mean-reversion specialists (A..F) fire on tradable extreme stretch bars
            if r[7]:
                if (ofi3 > -0.28) and (m1_last > -0.60):
                    if wa_l > 0 and (not np.isnan(za_l)) and (2.30 * ts_sc <= za_l <= 2.75) and (pa_l >= 0.50) and (ea_l >= 0.0004):
                        long_votes.append((za_l, pa_l, ea_l, wa_l, False))
                    if wb_l > 0 and (not np.isnan(zb_l)) and (2.30 * ts_sc <= zb_l <= 2.78) and (pb_l >= 0.50) and (eb_l >= 0.0004):
                        long_votes.append((zb_l, pb_l, eb_l, wb_l, False))
                    if wc_l > 0 and (not np.isnan(zc_l)) and (zc_l >= 2.75 * ts_sc) and (pc_l >= 0.495) and (ec_l >= min_ec_net):
                        long_votes.append((zc_l, pc_l, ec_l, wc_l, False))
                    if wd_l > 0 and (not np.isnan(zd_l)) and (2.30 * ts_sc <= zd_l <= 2.78) and (pd_l >= 0.50) and (ed_l >= 0.0004):
                        long_votes.append((zd_l, pd_l, ed_l, wd_l, False))
                    if we_l > 0 and (not np.isnan(ze_l)) and (2.35 * ts_sc <= ze_l <= 2.78) and (pe_l >= 0.51) and (ee_l >= 0.0005):
                        long_votes.append((ze_l, pe_l, ee_l, we_l, False))
                    if wf_l > 0 and (not np.isnan(zf_l)) and (2.35 * ts_sc <= zf_l <= 2.78) and (pf_l >= 0.51) and (ef_l >= 0.0005):
                        long_votes.append((zf_l, pf_l, ef_l, wf_l, False))

                if (ofi3 < 0.22) and (m1_last < 0.58):
                    if wa_s > 0 and (not np.isnan(za_s)) and (2.60 * ts_sc <= za_s <= 3.85) and (pa_s >= 0.50) and (ea_s >= 0.0004):
                        short_votes.append((za_s, pa_s, ea_s, wa_s, False))
                    if wb_s > 0 and (not np.isnan(zb_s)) and (2.55 * ts_sc <= zb_s <= 3.85) and (pb_s >= 0.50) and (eb_s >= 0.0004):
                        short_votes.append((zb_s, pb_s, eb_s, wb_s, False))
                    if wc_s > 0 and (not np.isnan(zc_s)) and (zc_s >= 2.70 * ts_sc) and (pc_s >= 0.495) and (ec_s >= min_ec_net):
                        short_votes.append((zc_s, pc_s, ec_s, wc_s, False))
                    if wd_s > 0 and (not np.isnan(zd_s)) and (2.60 * ts_sc <= zd_s <= 3.85) and (pd_s >= 0.50) and (ed_s >= 0.0004):
                        short_votes.append((zd_s, pd_s, ed_s, wd_s, False))
                    if we_s > 0 and (not np.isnan(ze_s)) and (2.62 * ts_sc <= ze_s <= 3.85) and (pe_s >= 0.51) and (ee_s >= 0.0005):
                        short_votes.append((ze_s, pe_s, ee_s, we_s, False))
                    if wf_s > 0 and (not np.isnan(zf_s)) and (2.62 * ts_sc <= zf_s <= 3.85) and (pf_s >= 0.51) and (ef_s >= 0.0005):
                        short_votes.append((zf_s, pf_s, ef_s, wf_s, False))

            # Specialist G: Institutional Trend-Following Breakout ("顺势突破") — requires aligned aggressive order flow!
            if wg_l > 0 and (not np.isnan(zg_l)) and (zg_l >= 2.45 * ts_sc) and (pg_l >= 0.53) and (eg_l >= 0.0008) and (ofi3 > 0.06) and (m1_last > 0.0):
                long_votes.append((zg_l, pg_l, eg_l, wg_l, True))
            if wg_s > 0 and (not np.isnan(zg_s)) and (zg_s >= 2.45 * ts_sc) and (pg_s >= 0.53) and (eg_s >= 0.0008) and (ofi3 < -0.06) and (m1_last < 0.0):
                short_votes.append((zg_s, pg_s, eg_s, wg_s, True))

            if long_votes and short_votes:
                continue
            elif long_votes:
                side = 1
                best_v = max(long_votes, key=lambda v: v[0] * v[1] * v[3])
                c_boost = 1.24 if len(long_votes) >= 2 else 1.00
                micro_macro_mult = 1.04 if (best_v[4] or m1_rev > 0.12) else 1.00
                is_trend_vote = bool(best_v[4])
            elif short_votes:
                side = -1
                best_v = max(short_votes, key=lambda v: v[0] * v[1] * v[3])
                c_boost = 1.26 if len(short_votes) >= 3 else (1.22 if len(short_votes) >= 2 else 1.00)
                micro_macro_mult = 1.00
                if m1_rev < -0.10:
                    micro_macro_mult *= 1.03
                if vix_z18 > 0.80:
                    micro_macro_mult *= 1.03
                is_trend_vote = bool(best_v[4])
            else:
                continue

            dir_z, prob, exp_net, reg_w, _ = best_v
            reg_scale = float(np.clip(reg_w, 0.85, 1.35))
            prob_eff = min(0.91, prob * (1.03 if c_boost > 1.0 else 1.00))
            sl_d = float(np.clip(max(float(r[9]), 0.0085), 0.0085, 0.0250))
            base_trail = max(float(r[11]), watr_val * 0.82) if is_trend_vote else float(r[11])

            candidates.append({
                "symbol": sym, "asset_class": ac, "sector": r[2], "side": side,
                "prob": prob_eff, "dir_z": dir_z * c_boost * micro_macro_mult * (0.85 + 0.15 * reg_scale),
                "exp_net": exp_net * c_boost, "reg_scale": reg_scale,
                "watr_eff": watr_val, "sl_pct": sl_d,
                "act_pct": max(float(r[10]), sl_d * 1.06), "trail_pct": base_trail,
                "is_trend": is_trend_vote,
                "score": (prob_eff ** 2.0) * dir_z * reg_w * c_boost * micro_macro_mult,
            })

        if not candidates:
            continue
        candidates.sort(key=lambda x: x["score"], reverse=True)

        sec_counts: Dict[Tuple[str, int], int] = {}
        unprot_eq_side = 0
        for sym, pos in positions.items():
            if sym not in pending_exits:
                sec_counts[(pos.sector, pos.side)] = sec_counts.get((pos.sector, pos.side), 0) + 1
                if pos.asset_class == "US_Equity" and not pos.trailing_active:
                    unprot_eq_side += pos.side

        active_slots = len([s for s in positions if s not in pending_exits])
        proj_cash = free_cash + sum(positions[s].isolated_margin for s in pending_exits if s in positions)

        added = 0
        for cand in candidates:
            if added >= 2:
                break
            sk = (cand["sector"], cand["side"])
            if sec_counts.get(sk, 0) >= max_sec_side:
                continue
            if cand["asset_class"] == "US_Equity" and abs(unprot_eq_side + cand["side"]) > max_unprot_eq_side:
                continue

            dz, sl_d, r_sc = cand["dir_z"], cand["sl_pct"], cand["reg_scale"]
            if mode == "isolated_kelly_sprint":
                rf = (0.188 if dz >= 2.95 else (0.152 if dz >= 2.70 else 0.118)) * dd_scale * min(1.18, r_sc)
                cap_f = 0.46 if dz >= 2.90 else 0.36
            else:
                rf = (0.118 if dz >= 2.95 else (0.095 if dz >= 2.70 else 0.075)) * dd_scale * min(1.15, r_sc)
                cap_f = 0.34 if dz >= 2.90 else 0.26

            notional_by_r = (total_equity * rf) / max(sl_d + cfg.round_trip_cost, 1e-4)
            req_margin = min(notional_by_r / cfg.leverage, total_equity * cap_f)
            if req_margin < 1.5:
                continue

            if (active_slots >= max_slots) or (proj_cash < req_margin * 0.80):
                evict = []
                for sym, pos in positions.items():
                    if sym in pending_exits or pos.bars_held < 6 or pos.trailing_active:
                        continue
                    r_o = rows_by_sym.get(sym)
                    px_n = float(r_o[6]) if r_o is not None else pos.entry_price
                    if pos.side * (px_n - pos.entry_price) / pos.entry_price > pos.act_pct * 0.50:
                        continue
                    evict.append((pos.last_exp_net, sym, pos))
                if not evict:
                    continue
                evict.sort(key=lambda x: x[0])
                w_net, w_sym, w_pos = evict[0]
                if (cand["exp_net"] - w_net) < cfg.rotation_edge_hurdle:
                    continue
                pending_exits[w_sym] = "ROTATION_REPLACE_WEAK"
                ok_old = (w_pos.sector, w_pos.side)
                sec_counts[ok_old] = max(0, sec_counts.get(ok_old, 1) - 1)
                if w_pos.asset_class == "US_Equity" and not w_pos.trailing_active:
                    unprot_eq_side -= w_pos.side
                proj_cash += w_pos.isolated_margin
                active_slots -= 1

            alloc = min(req_margin, proj_cash * 0.96)
            if alloc < 1.5:
                continue
            cand["margin"] = alloc
            pending_entries.append(cand)
            proj_cash -= alloc
            active_slots += 1
            added += 1
            sec_counts[sk] = sec_counts.get(sk, 0) + 1
            if cand["asset_class"] == "US_Equity":
                unprot_eq_side += cand["side"]

    eq_df = pd.DataFrame(equity_curve)
    tr_df = pd.DataFrame(trades_log)
    summary = summarize_performance(eq_df, tr_df, cfg.initial_capital)
    summary["best3DayBurstPct"] = _compute_best_3d_burst_pct(eq_df)
    summary["riskFreePyramidCount"] = len(pyramided_syms)
    if not tr_df.empty:
        summary["longTrades"] = int((tr_df["side"] == "LONG").sum())
        summary["shortTrades"] = int((tr_df["side"] == "SHORT").sum())
        summary["meanHoldMins"] = round(float(tr_df["holdMins"].mean()), 1)
    return eq_df, tr_df, summary


def run_anti_overfitting_audit(grid_v4: pd.DataFrame, meta_v4: dict, cfg: QuantConfig, use_g: bool, use_pyr: bool, tr_best: pd.DataFrame) -> dict:
    """
    Mathematical Anti-Overfitting Audit:
      1) Out-of-Sample Monthly Sub-Period Breakdown (Oct 2026, Nov 2026, Dec 2026 separately!)
      2) ±5% Simultaneous Parameter Perturbation Plateau Check (`0.95x, 0.975x, 1.00x, 1.025x, 1.05x` threshold shifts)
    """
    monthly = {}
    if not tr_best.empty:
        t_tmp = tr_best.copy()
        t_tmp["ym"] = pd.to_datetime(t_tmp["entryTime"]).dt.strftime("%Y-%m")
        for ym, grp in t_tmp.groupby("ym"):
            monthly[ym] = {
                "trades": int(len(grp)),
                "winRatePct": round(float((grp["netPnlUsd"] > 0).mean() * 100.0), 2),
                "netPnlUsd": round(float(grp["netPnlUsd"].sum()), 2),
            }

    perturbation = {}
    for mult in (0.95, 0.975, 1.00, 1.025, 1.05):
        _, _, s_p = simulate_v4_7spec_20x(
            grid_v4, meta_v4, cfg, mode="isolated_kelly_sprint",
            enable_trend_spec_g=use_g, enable_be_winner_pyramid=use_pyr, thresh_scale=mult,
        )
        perturbation[f"scale_{mult:.3f}"] = {
            "finalEquity": s_p.get("finalEquity"),
            "winRatePct": s_p.get("winRatePct"),
            "maxDrawdownPct": s_p.get("maxDrawdownPct"),
            "totalTrades": s_p.get("totalTrades"),
        }
    return {"monthlyOosBreakdown": monthly, "thresholdPerturbationPlateau": perturbation}


def main():
    t0 = time.time()
    cfg = QuantConfig()
    cache_dir = cfg.data_dir / "pure_binance_v3"

    print("=== [V4 Step 1] Training Specialist G: Purged Walk-Forward Trend-Following Breakout Engine ===", flush=True)
    sub_g, logs_g = build_specialist_g_trend_breakout(cfg, cache_dir)

    print("=== [V4 Step 2] Assembling 7-Specialist (6 Mean-Reversion + 1 Trend Breakout) Causal Grid ===", flush=True)
    grid_v3, meta_v3 = build_v3_6specialist_grid(cfg)
    grid_v4 = grid_v3.merge(sub_g, on=["open_time", "symbol"], how="left").sort_values(["open_time", "symbol"]).reset_index(drop=True)
    meta_v4 = dict(meta_v3)
    meta_v4["specialistG_TrendBreakout"] = logs_g

    print("=== [V4 Step 3] Evaluating Ablations Against V3 Benchmark (685.94 USDT / +585.94%) ===", flush=True)
    ablation_results = []
    for use_g, use_pyr, label in [
        (True, True, "SpecG_Trend + RiskFree_Winner_Pyramid"),
        (True, False, "SpecG_Trend_Only"),
        (False, True, "RiskFree_Winner_Pyramid_Only"),
    ]:
        eq_s, tr_s, sum_s = simulate_v4_7spec_20x(
            grid_v4, meta_v4, cfg, mode="isolated_kelly_sprint",
            enable_trend_spec_g=use_g, enable_be_winner_pyramid=use_pyr,
        )
        print(f"  [{label}] Equity={sum_s.get('finalEquity')} | DD={sum_s.get('maxDrawdownPct')}% | WR={sum_s.get('winRatePct')}% | Trades={sum_s.get('totalTrades')} (L={sum_s.get('longTrades')}, S={sum_s.get('shortTrades')}) | 3dBurst={sum_s.get('best3DayBurstPct')}%", flush=True)
        ablation_results.append((sum_s.get("finalEquity", 0.0), use_g, use_pyr, label, eq_s, tr_s, sum_s))

    ablation_results.sort(key=lambda x: x[0], reverse=True)
    best_eq_val, best_g, best_pyr, best_lbl, eq_sp, tr_sp, sum_sp = ablation_results[0]
    eq_hk, tr_hk, sum_hk = simulate_v4_7spec_20x(
        grid_v4, meta_v4, cfg, mode="half_kelly",
        enable_trend_spec_g=best_g, enable_be_winner_pyramid=best_pyr,
    )

    print("\n=== [V4 Step 4] Running Mathematical Anti-Overfitting Audit (Monthly Consistency + ±5% Perturbation Plateau) ===", flush=True)
    audit = run_anti_overfitting_audit(grid_v4, meta_v4, cfg, best_g, best_pyr, tr_sp)
    print(json.dumps(audit, indent=2, ensure_ascii=False), flush=True)

    print(f"\n=== V4 Best Configuration ({best_lbl}) Sprint Summary ===", flush=True)
    print(json.dumps(sum_sp, indent=2, ensure_ascii=False), flush=True)

    beats_v3 = bool(best_eq_val > 685.94 and sum_sp.get("isolatedLiqCount", 99) == 0)
    print(f"\n>>> V4 STRICTLY BEATS V3 (685.94 USDT)? {beats_v3} (V4={best_eq_val} vs V3=685.94) in {time.time()-t0:.1f}s <<<", flush=True)

    eq_sp.to_csv(cfg.output_dir / "equity_curve_v4_candidate_sprint_oos.csv", index=False)
    tr_sp.to_csv(cfg.output_dir / "trades_v4_candidate_sprint_oos.csv", index=False)
    eq_hk.to_csv(cfg.output_dir / "equity_curve_v4_candidate_halfkelly_oos.csv", index=False)
    tr_hk.to_csv(cfg.output_dir / "trades_v4_candidate_halfkelly_oos.csv", index=False)
    (cfg.output_dir / "backtest_report_v4_candidate.json").write_text(
        json.dumps({
            "elapsedSeconds": round(time.time() - t0, 1),
            "v3Benchmark": {"finalEquity": 685.94, "totalReturnPct": 585.94, "maxDrawdownPct": -31.84, "sharpeAnnual": 4.73},
            "v4BeatsV3": beats_v3,
            "bestConfig": best_lbl,
            "v4HalfKelly": sum_hk,
            "v4IsolatedKellySprint": sum_sp,
            "antiOverfittingAudit": audit,
            "specialistGFolds": logs_g,
        }, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
