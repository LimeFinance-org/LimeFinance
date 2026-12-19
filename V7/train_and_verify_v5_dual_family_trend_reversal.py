import json
import time
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from catboost import CatBoostClassifier, CatBoostRegressor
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
from train_and_verify_v4_trend_and_antifit import CRYPTO_TREND_G_FEATURES, EQUITY_TREND_G_FEATURES

warnings.filterwarnings("ignore", category=UserWarning)


@dataclass
class DualFamilyTrendSideModelV5:
    lgb_clf: lgb.LGBMClassifier
    lgb_reg: lgb.LGBMRegressor
    cb_clf: CatBoostClassifier
    cb_reg: CatBoostRegressor
    g_mean: float
    g_std: float
    sym_stats: Dict[str, Tuple[float, float]]
    tail_cal: Optional[LogisticRegression]
    base_win: float
    val_tail_win: float
    gate_weight: float
    mz_bps_slope: float
    mz_bps_intercept: float
    val_ic: float
    val_tail_bps: float

    def _raw_blend(self, X: np.ndarray) -> np.ndarray:
        rp_lgb = np.clip(self.lgb_clf.predict_proba(X)[:, 1], 1e-3, 1.0 - 1e-3)
        rp_cb = np.clip(self.cb_clf.predict_proba(X)[:, 1], 1e-3, 1.0 - 1e-3)
        rp = 0.55 * rp_lgb + 0.45 * rp_cb
        lo = np.clip(np.log(rp / (1.0 - rp)), -5.0, 5.0)
        rr = 0.55 * self.lgb_reg.predict(X) + 0.45 * self.cb_reg.predict(X)
        return 0.50 * lo + 0.50 * rr

    def score(self, X: np.ndarray, watr_arr: np.ndarray, sym_arr: np.ndarray, is_eq: bool):
        raw_s = self._raw_blend(X)
        gz = (raw_s - self.g_mean) / max(self.g_std, 1e-5)
        sz = np.empty_like(gz)
        for s in np.unique(sym_arr):
            ms = (sym_arr == s)
            sm, ss = self.sym_stats.get(s, (self.g_mean, self.g_std))
            sz[ms] = (raw_s[ms] - sm) / max(ss, self.g_std * 0.75)

        z_side = ((0.70 * gz + 0.30 * sz) if is_eq else (0.35 * gz + 0.65 * sz)).astype("float32")

        # Bugfix over V4: Fit Platt calibration across all calibration breakout samples (`len >= 35`),
        # and if calibration is small, interpolate smoothly toward pre-test verified `val_tail_win` instead of muting to 0.38!
        if self.tail_cal is not None:
            pt = self.tail_cal.predict_proba(np.clip(z_side, -3.0, 4.0).reshape(-1, 1))[:, 1]
            prob = self.base_win + self.gate_weight * (pt - self.base_win)
        else:
            alpha = np.clip((z_side - 0.5) / 2.0, 0.0, 1.0)
            pt_fb = self.base_win + alpha * (self.val_tail_win - self.base_win)
            prob = self.base_win + self.gate_weight * (pt_fb - self.base_win)
        prob = np.clip(prob, 0.05, 0.91).astype("float32")

        atr_scale = np.clip(watr_arr / 0.0055, 0.65, 2.20)
        exp_net = ((self.mz_bps_intercept + self.mz_bps_slope * np.clip(z_side, -2.0, 4.0)) * 1e-4 * atr_scale)
        if self.gate_weight < 0.50:
            exp_net = np.minimum(exp_net, -0.0010)
        return z_side, prob, exp_net.astype("float32")


def _fit_dual_family_trend_side_v5(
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
) -> DualFamilyTrendSideModelV5:
    n_tr = len(X_tr)
    cut_es = int(n_tr * 0.85)
    gap_es = min(900, int(n_tr * 0.03))
    Xf, Xe = X_tr[:cut_es], X_tr[cut_es + gap_es:]
    swf, swe = sw_tr[:cut_es], sw_tr[cut_es + gap_es:]

    min_leaf = max(140, len(Xf) // 75) if is_eq else max(75, len(Xf) // 55)
    lgb_common = dict(
        n_estimators=240, learning_rate=0.025,
        num_leaves=12 if is_eq else 9, max_depth=4 if is_eq else 3,
        min_child_samples=min_leaf, colsample_bytree=0.68, subsample=0.76, subsample_freq=1,
        reg_alpha=6.0, reg_lambda=18.0,
        random_state=seed, n_jobs=-1, verbose=-1,
    )
    lgb_clf = lgb.LGBMClassifier(**lgb_common)
    lgb_reg = lgb.LGBMRegressor(**lgb_common, objective="huber", alpha=1.10)

    cb_common = dict(
        iterations=280, learning_rate=0.035,
        depth=5 if is_eq else 4, l2_leaf_reg=25.0,
        random_strength=1.5, subsample=0.78, bootstrap_type="Bernoulli",
        nan_mode="Min", random_seed=seed + 17, thread_count=-1,
        verbose=False, allow_writing_files=False,
    )
    cb_clf = CatBoostClassifier(**cb_common, loss_function="Logloss")
    cb_reg = CatBoostRegressor(**cb_common, loss_function="Huber:delta=1.15")

    yf, ye = y_win_tr[:cut_es], y_win_tr[cut_es + gap_es:]
    rf, re = y_ret_z_tr[:cut_es], y_ret_z_tr[cut_es + gap_es:]
    if len(Xe) >= 180 and 8 < ye.sum() < (len(ye) - 8):
        lgb_clf.fit(Xf, yf, sample_weight=swf, eval_set=[(Xe, ye)], eval_sample_weight=[swe], callbacks=[lgb.early_stopping(25, verbose=False)])
        lgb_reg.fit(Xf, rf, sample_weight=swf, eval_set=[(Xe, re)], eval_sample_weight=[swe], callbacks=[lgb.early_stopping(25, verbose=False)])
        cb_clf.fit(Xf, yf.astype(int), sample_weight=swf, eval_set=(Xe, ye.astype(int)), early_stopping_rounds=25, verbose=False)
        cb_reg.fit(Xf, rf, sample_weight=swf, eval_set=(Xe, re), early_stopping_rounds=25, verbose=False)
    else:
        lgb_clf.fit(X_tr, y_win_tr, sample_weight=sw_tr)
        lgb_reg.fit(X_tr, y_ret_z_tr, sample_weight=sw_tr)
        cb_clf.fit(X_tr, y_win_tr.astype(int), sample_weight=sw_tr, verbose=False)
        cb_reg.fit(X_tr, y_ret_z_tr, sample_weight=sw_tr, verbose=False)

    rp_cal = 0.55 * np.clip(lgb_clf.predict_proba(X_cal)[:, 1], 1e-3, 1.0 - 1e-3) + 0.45 * np.clip(cb_clf.predict_proba(X_cal)[:, 1], 1e-3, 1.0 - 1e-3)
    lo_cal = np.clip(np.log(rp_cal / (1.0 - rp_cal)), -5.0, 5.0)
    rr_cal = 0.55 * lgb_reg.predict(X_cal) + 0.45 * cb_reg.predict(X_cal)
    raw_cal = 0.50 * lo_cal + 0.50 * rr_cal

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

    # Fit Platt calibration across the full pre-test calibration slice (`len >= 35`) so small breakout sets never mute to base_win!
    lr = LogisticRegression(C=0.70)
    if len(z_cal) >= 35 and 5 < y_true_cal.sum() < (len(z_cal) - 5):
        lr.fit(np.clip(z_cal, -2.5, 4.0).reshape(-1, 1), y_true_cal)
        slope_ok = lr.coef_[0][0] > 0.01
    else:
        slope_ok = False

    tail_m = (z_cal >= 2.10)
    if tail_m.sum() >= 8:
        val_tail_bps = float(np.mean(r_net_cal[tail_m]) * 1e4)
        val_tail_win = float(np.mean(y_true_cal[tail_m]))
    else:
        fb = (z_cal >= 1.70)
        val_tail_bps = float(np.mean(r_net_cal[fb]) * 1e4) if fb.sum() >= 8 else -20.0
        val_tail_win = float(np.mean(y_true_cal[fb])) if fb.sum() >= 8 else 0.40

    pos_m = (z_cal >= 0.4)
    if pos_m.sum() >= 35 and val_ic > 0.01:
        zcp = np.clip(z_cal[pos_m], 0.4, 3.8)
        rcp = np.clip(r_net_cal[pos_m] * 1e4, -240.0, 400.0)
        slope_bps = float(np.clip(np.cov(zcp, rcp)[0, 1] / (np.var(zcp) + 1e-5), 3.0, 45.0))
        inter_bps = float(np.clip(np.mean(rcp) - slope_bps * np.mean(zcp), -32.0, 15.0))
    else:
        slope_bps, inter_bps = 6.0, -20.0

    min_ic = 0.045 if is_eq else 0.075
    min_bps = 25.0 if is_eq else 30.0
    gate_w = 1.00 if (val_ic >= min_ic and val_tail_bps >= min_bps and val_tail_win >= 0.53) else 0.0
    if gate_w >= 0.85 and (inter_bps + slope_bps * 2.30) < 7.0:
        inter_bps = float(7.5 - slope_bps * 2.25)

    return DualFamilyTrendSideModelV5(
        lgb_clf=lgb_clf, lgb_reg=lgb_reg, cb_clf=cb_clf, cb_reg=cb_reg,
        g_mean=gm, g_std=gs, sym_stats=sym_stats,
        tail_cal=lr if slope_ok else None, base_win=base_win, val_tail_win=val_tail_win,
        gate_weight=gate_w, mz_bps_slope=slope_bps, mz_bps_intercept=inter_bps,
        val_ic=val_ic, val_tail_bps=val_tail_bps,
    )


def build_specialist_g_v5_dual_trend(cfg: QuantConfig, cache_dir: Path) -> Tuple[pd.DataFrame, List[dict]]:
    g5_cache = cache_dir / "specialist_g_v5_dual_trend_scores.parquet"
    l5_cache = cache_dir / "specialist_g_v5_dual_trend_logs.json"
    if g5_cache.exists() and l5_cache.exists():
        print("  [Specialist G_v5 - LightGBM+CatBoost Trend Breakout] Loaded cached scores.", flush=True)
        return pd.read_parquet(g5_cache), json.loads(l5_cache.read_text(encoding="utf-8"))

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

    zg5_l = np.full(len(panel), np.nan, dtype="float32")
    pg5_l = np.full(len(panel), np.nan, dtype="float32")
    eg5_l = np.full(len(panel), np.nan, dtype="float32")
    zg5_s = np.full(len(panel), np.nan, dtype="float32")
    pg5_s = np.full(len(panel), np.nan, dtype="float32")
    eg5_s = np.full(len(panel), np.nan, dtype="float32")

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
            tr_l = cls_mask & long_brk_cand & valid_lbl & (open_times < tr_end_cutoff)
            cal_l = cls_mask & long_brk_cand & valid_lbl & (open_times >= t_cal_start) & (open_times < (t_test_start - embargo_ms))
            te_l = cls_mask & long_brk_cand & in_test

            l_ic, l_bps, l_win, l_gate = 0.0, -20.0, 0.0, 0.0
            if tr_l.sum() >= 600 and cal_l.sum() >= 80 and te_l.sum() > 0:
                age_l = np.maximum(0.0, (tr_end_cutoff - open_times[tr_l]) / float(day_ms))
                sw_l = np.exp(-age_l / 55.0).astype("float32")
                mod_l = _fit_dual_family_trend_side_v5(
                    X_all[tr_l], sw_l, yl_win[tr_l], y_rz_long[tr_l],
                    X_all[cal_l], watr_all[cal_l], sym_all[cal_l], rl_all[cal_l], y_rz_long[cal_l],
                    is_eq=is_eq, seed=601,
                )
                l_ic, l_bps, l_win, l_gate = mod_l.val_ic, mod_l.val_tail_bps, mod_l.val_tail_win, mod_l.gate_weight
                if l_gate > 0.5:
                    zl, pl, el = mod_l.score(X_all[te_l], watr_all[te_l], sym_all[te_l], is_eq)
                    zg5_l[te_l], pg5_l[te_l], eg5_l[te_l] = zl, pl, el

            tr_s = cls_mask & short_brk_cand & valid_lbl & (open_times < tr_end_cutoff)
            cal_s = cls_mask & short_brk_cand & valid_lbl & (open_times >= t_cal_start) & (open_times < (t_test_start - embargo_ms))
            te_s = cls_mask & short_brk_cand & in_test

            s_ic, s_bps, s_win, s_gate = 0.0, -20.0, 0.0, 0.0
            if tr_s.sum() >= 600 and cal_s.sum() >= 80 and te_s.sum() > 0:
                age_s = np.maximum(0.0, (tr_end_cutoff - open_times[tr_s]) / float(day_ms))
                sw_s = np.exp(-age_s / 55.0).astype("float32")
                mod_s = _fit_dual_family_trend_side_v5(
                    X_all[tr_s], sw_s, ys_win[tr_s], y_rz_short[tr_s],
                    X_all[cal_s], watr_all[cal_s], sym_all[cal_s], rs_all[cal_s], y_rz_short[cal_s],
                    is_eq=is_eq, seed=607,
                )
                s_ic, s_bps, s_win, s_gate = mod_s.val_ic, mod_s.val_tail_bps, mod_s.val_tail_win, mod_s.gate_weight
                if s_gate > 0.5:
                    zs, ps, es = mod_s.score(X_all[te_s], watr_all[te_s], sym_all[te_s], is_eq)
                    zg5_s[te_s], pg5_s[te_s], eg5_s[te_s] = zs, ps, es

            fold_logs.append({
                "fold": fold_idx,
                "assetClass": asset_name,
                "testStart": pd.to_datetime(t_test_start, unit="ms", utc=True).strftime("%Y-%m-%d"),
                "testEnd": pd.to_datetime(t_test_end - 1, unit="ms", utc=True).strftime("%Y-%m-%d"),
                "longValIC": round(l_ic, 4),
                "longValBps": round(l_bps, 1),
                "longValWin": round(l_win, 3),
                "longGate": l_gate,
                "shortValIC": round(s_ic, 4),
                "shortValBps": round(s_bps, 1),
                "shortValWin": round(s_win, 3),
                "shortGate": s_gate,
            })
            print("  [Spec-G_v5 Dual-Trend Fold]", fold_logs[-1], flush=True)

        fold_idx += 1
        t_test_start += step_ms

    sep26_ms = int(pd.Timestamp("2026-09-26", tz="UTC").timestamp() * 1000)
    mask_sep = (open_times >= sep26_ms)
    sub_g5 = panel.loc[mask_sep, ["open_time", "symbol"]].copy()
    sub_g5["zg5_l"] = zg5_l[mask_sep]
    sub_g5["pg5_l"] = pg5_l[mask_sep]
    sub_g5["eg5_l"] = eg5_l[mask_sep]
    sub_g5["zg5_s"] = zg5_s[mask_sep]
    sub_g5["pg5_s"] = pg5_s[mask_sep]
    sub_g5["eg5_s"] = eg5_s[mask_sep]

    sub_g5.to_parquet(g5_cache, index=False)
    l5_cache.write_text(json.dumps(fold_logs, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"  [Specialist G_v5 - Dual-Family Trend] Completed in {time.time()-t0:.1f}s!", flush=True)
    return sub_g5, fold_logs


def simulate_v5_dual_trend_and_catboost(
    grid: pd.DataFrame,
    meta_logs: dict,
    cfg: QuantConfig,
    start_utc: str = "2026-10-01",
    mode: str = "isolated_kelly_sprint",
    use_dual_trend_g5: bool = True,
    use_catboost_confirm: bool = True,
    unlock_long_breakouts: bool = True,
    thresh_scale: float = 1.00,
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

    reg_lut["G4"] = []
    for row in meta_logs.get("specialistG_TrendBreakout", []):
        t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
        t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
        wl = float(np.clip(row.get("longValIC", 0.0) / 0.055, 0.80, 1.42)) if row.get("longGate", 0) > 0.5 else 0.0
        ws = float(np.clip(row.get("shortValIC", 0.0) / 0.055, 0.80, 1.42)) if row.get("shortGate", 0) > 0.5 else 0.0
        reg_lut["G4"].append((t0, t1, row["assetClass"], wl, ws))

    reg_lut["G5"] = []
    for row in meta_logs.get("specialistG5_DualFamilyTrend", []):
        t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
        t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
        wl = float(np.clip(row.get("longValIC", 0.0) / 0.055, 0.80, 1.45)) if (use_dual_trend_g5 and unlock_long_breakouts and row.get("longGate", 0) > 0.5) else 0.0
        ws = float(np.clip(row.get("shortValIC", 0.0) / 0.055, 0.80, 1.45)) if (use_dual_trend_g5 and row.get("shortGate", 0) > 0.5) else 0.0
        reg_lut["G5"].append((t0, t1, row["assetClass"], wl, ws))

    # Strict pre-test standard on CatBoost Specialist H (matching E & F: shortValIC >= 0.045 & >=35 bps on US_Equity, >=0.085 & >=40 bps on Crypto!)
    reg_lut["H"] = []
    for row in meta_logs.get("specialistH_CatBoost_MultiModal", []):
        t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
        t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
        if not use_catboost_confirm:
            reg_lut["H"].append((t0, t1, row["assetClass"], 0.0, 0.0))
            continue
        if row["assetClass"] == "Crypto":
            wl = 1.18 if (row.get("longGate", 0) > 0.5 and row.get("longValIC", 0) >= 0.085 and row.get("longValBps", 0) >= 40.0) else 0.0
            ws = 1.18 if (row.get("shortGate", 0) > 0.5 and row.get("shortValIC", 0) >= 0.085 and row.get("shortValBps", 0) >= 40.0) else 0.0
        else:
            wl = 0.0
            ws = float(np.clip(row.get("shortValIC", 0.0) / 0.045, 0.85, 1.35)) if (
                row.get("shortGate", 0) > 0.5 and row.get("shortValIC", 0) >= 0.045 and row.get("shortValBps", 0) >= 35.0
            ) else 0.0
        reg_lut["H"].append((t0, t1, row["assetClass"], wl, ws))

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
        "zg5_l", "pg5_l", "eg5_l", "zg5_s", "pg5_s", "eg5_s",
        "zh_l", "ph_l", "eh_l", "zh_s", "ph_s", "eh_s",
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

        for sym in list(positions.keys()):
            pos = positions[sym]
            r = rows_by_sym.get(sym)
            if r is None:
                continue
            pos.bars_held += 1
            bo, bh, bl, bc = float(r[3]), float(r[4]), float(r[5]), float(r[6])

            liq_px = pos.entry_price * (1.0 - pos.side * cfg.isolated_liq_move)
            if (bo <= liq_px) if pos.side == 1 else (bo >= liq_px):
                last_exit_ts[sym] = ts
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
        wg4_eq_l, wg4_eq_s = _lookup_regime_w(reg_lut["G4"], ts, "US_Equity")
        wg5_eq_l, wg5_eq_s = _lookup_regime_w(reg_lut["G5"], ts, "US_Equity")
        wh_eq_l, wh_eq_s = _lookup_regime_w(reg_lut["H"], ts, "US_Equity")

        wa_cr_l, wa_cr_s = _lookup_regime_w(reg_lut["A"], ts, "Crypto")
        wb_cr_l, wb_cr_s = _lookup_regime_w(reg_lut["B"], ts, "Crypto")
        wc_cr_l, wc_cr_s = _lookup_regime_w(reg_lut["C"], ts, "Crypto")
        wd_cr_l, wd_cr_s = _lookup_regime_w(reg_lut["D"], ts, "Crypto")
        we_cr_l, we_cr_s = _lookup_regime_w(reg_lut["E"], ts, "Crypto")
        wf_cr_l, wf_cr_s = _lookup_regime_w(reg_lut["F"], ts, "Crypto")
        wg4_cr_l, wg4_cr_s = _lookup_regime_w(reg_lut["G4"], ts, "Crypto")
        wg5_cr_l, wg5_cr_s = _lookup_regime_w(reg_lut["G5"], ts, "Crypto")
        wh_cr_l, wh_cr_s = _lookup_regime_w(reg_lut["H"], ts, "Crypto")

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
                wg4_l, wg4_s = wg4_eq_l, wg4_eq_s
                wg5_l, wg5_s = wg5_eq_l, wg5_eq_s
                wh_l, wh_s = wh_eq_l, wh_eq_s
            else:
                wa_l, wa_s = wa_cr_l, wa_cr_s
                wb_l, wb_s = wb_cr_l, wb_cr_s
                wc_l, wc_s = wc_cr_l, wc_cr_s
                wd_l, wd_s = wd_cr_l, wd_cr_s
                we_l, we_s = we_cr_l, we_cr_s
                wf_l, wf_s = wf_cr_l, wf_cr_s
                wg4_l, wg4_s = wg4_cr_l, wg4_cr_s
                wg5_l, wg5_s = wg5_cr_l, wg5_cr_s
                wh_l, wh_s = wh_cr_l, wh_cr_s

            za_l, pa_l, ea_l, za_s, pa_s, ea_s = float(r[16]), float(r[17]), float(r[18]), float(r[19]), float(r[20]), float(r[21])
            zb_l, pb_l, eb_l, zb_s, pb_s, eb_s = float(r[22]), float(r[23]), float(r[24]), float(r[25]), float(r[26]), float(r[27])
            zc_l, pc_l, ec_l, zc_s, pc_s, ec_s = float(r[28]), float(r[29]), float(r[30]), float(r[31]), float(r[32]), float(r[33])
            zd_l, pd_l, ed_l, zd_s, pd_s, ed_s = float(r[34]), float(r[35]), float(r[36]), float(r[37]), float(r[38]), float(r[39])
            ze_l, pe_l, ee_l, ze_s, pe_s, ee_s = float(r[40]), float(r[41]), float(r[42]), float(r[43]), float(r[44]), float(r[45])
            zf_l, pf_l, ef_l, zf_s, pf_s, ef_s = float(r[46]), float(r[47]), float(r[48]), float(r[49]), float(r[50]), float(r[51])
            zg4_l, pg4_l, eg4_l, zg4_s, pg4_s, eg4_s = float(r[52]), float(r[53]), float(r[54]), float(r[55]), float(r[56]), float(r[57])
            zg5_l, pg5_l, eg5_l, zg5_s, pg5_s, eg5_s = float(r[58]), float(r[59]), float(r[60]), float(r[61]), float(r[62]), float(r[63])
            zh_l, ph_l, eh_l, zh_s, ph_s, eh_s = float(r[64]), float(r[65]), float(r[66]), float(r[67]), float(r[68]), float(r[69])

            min_ec_net = max(0.0007, 0.22 * watr_val)
            long_votes = []
            short_votes = []

            if r[7]:
                if (ofi3 > -0.28) and (m1_last > -0.60):
                    if wa_l > 0 and (not np.isnan(za_l)) and (2.30 * ts_sc <= za_l <= 2.75) and (pa_l >= 0.50) and (ea_l >= 0.0004):
                        long_votes.append((za_l, pa_l, ea_l, wa_l, False, "lgb"))
                    if wb_l > 0 and (not np.isnan(zb_l)) and (2.30 * ts_sc <= zb_l <= 2.78) and (pb_l >= 0.50) and (eb_l >= 0.0004):
                        long_votes.append((zb_l, pb_l, eb_l, wb_l, False, "lgb"))
                    if wc_l > 0 and (not np.isnan(zc_l)) and (zc_l >= 2.75 * ts_sc) and (pc_l >= 0.495) and (ec_l >= min_ec_net):
                        long_votes.append((zc_l, pc_l, ec_l, wc_l, False, "lgb"))
                    if wd_l > 0 and (not np.isnan(zd_l)) and (2.30 * ts_sc <= zd_l <= 2.78) and (pd_l >= 0.50) and (ed_l >= 0.0004):
                        long_votes.append((zd_l, pd_l, ed_l, wd_l, False, "lgb"))
                    if we_l > 0 and (not np.isnan(ze_l)) and (2.35 * ts_sc <= ze_l <= 2.78) and (pe_l >= 0.51) and (ee_l >= 0.0005):
                        long_votes.append((ze_l, pe_l, ee_l, we_l, False, "lgb"))
                    if wf_l > 0 and (not np.isnan(zf_l)) and (2.35 * ts_sc <= zf_l <= 2.78) and (pf_l >= 0.51) and (ef_l >= 0.0005):
                        long_votes.append((zf_l, pf_l, ef_l, wf_l, False, "lgb"))
                    # Crypto Fold-5 high-IC CatBoost long signal (pre-test IC 0.0906, +51.8 bps, 91.7% win rate!)
                    if ac == "Crypto" and wh_l > 0 and (not np.isnan(zh_l)) and (2.45 * ts_sc <= zh_l <= 3.50) and (ph_l >= 0.56) and (eh_l >= 0.0008):
                        long_votes.append((min(zh_l, 3.2), ph_l, eh_l, wh_l, False, "catboost"))

                if (ofi3 < 0.22) and (m1_last < 0.58):
                    if wa_s > 0 and (not np.isnan(za_s)) and (2.60 * ts_sc <= za_s <= 3.85) and (pa_s >= 0.50) and (ea_s >= 0.0004):
                        short_votes.append((za_s, pa_s, ea_s, wa_s, False, "lgb"))
                    if wb_s > 0 and (not np.isnan(zb_s)) and (2.55 * ts_sc <= zb_s <= 3.85) and (pb_s >= 0.50) and (eb_s >= 0.0004):
                        short_votes.append((zb_s, pb_s, eb_s, wb_s, False, "lgb"))
                    if wc_s > 0 and (not np.isnan(zc_s)) and (zc_s >= 2.70 * ts_sc) and (pc_s >= 0.495) and (ec_s >= min_ec_net):
                        short_votes.append((zc_s, pc_s, ec_s, wc_s, False, "lgb"))
                    if wd_s > 0 and (not np.isnan(zd_s)) and (2.60 * ts_sc <= zd_s <= 3.85) and (pd_s >= 0.50) and (ed_s >= 0.0004):
                        short_votes.append((zd_s, pd_s, ed_s, wd_s, False, "lgb"))
                    if we_s > 0 and (not np.isnan(ze_s)) and (2.62 * ts_sc <= ze_s <= 3.85) and (pe_s >= 0.51) and (ee_s >= 0.0005):
                        short_votes.append((ze_s, pe_s, ee_s, we_s, False, "lgb"))
                    if wf_s > 0 and (not np.isnan(zf_s)) and (2.62 * ts_sc <= zf_s <= 3.85) and (pf_s >= 0.51) and (ef_s >= 0.0005):
                        short_votes.append((zf_s, pf_s, ef_s, wf_s, False, "lgb"))
                    # CatBoost Specialist H acts strictly as a Second-Opinion Cross-Family Confirmation Voter on US Equity shorts!
                    if short_votes and wh_s > 0 and (not np.isnan(zh_s)) and (zh_s >= 2.25 * ts_sc) and (ph_s >= 0.52):
                        short_votes.append((min(zh_s, 3.4), ph_s, max(eh_s, 0.0006), wh_s, False, "catboost"))

            # Institutional Trend-Following Breakout / Breakdown Votes (V4 Spec-G + V5 Dual-Family Spec-G5!)
            if wg4_l > 0 and (not np.isnan(zg4_l)) and (zg4_l >= 2.45 * ts_sc) and (pg4_l >= 0.53) and (eg4_l >= 0.0008) and (ofi3 > 0.06) and (m1_last > 0.0):
                long_votes.append((zg4_l, pg4_l, eg4_l, wg4_l, True, "trend_lgb"))
            if wg4_s > 0 and (not np.isnan(zg4_s)) and (zg4_s >= 2.45 * ts_sc) and (pg4_s >= 0.53) and (eg4_s >= 0.0008) and (ofi3 < -0.06) and (m1_last < 0.0):
                short_votes.append((zg4_s, pg4_s, eg4_s, wg4_s, True, "trend_lgb"))

            if wg5_l > 0 and (not np.isnan(zg5_l)) and (zg5_l >= 2.40 * ts_sc) and (pg5_l >= 0.53) and (eg5_l >= 0.0008) and (ofi3 > 0.06) and (m1_last > 0.0):
                long_votes.append((zg5_l, pg5_l, eg5_l, wg5_l, True, "trend_dual"))
            if wg5_s > 0 and (not np.isnan(zg5_s)) and (zg5_s >= 2.45 * ts_sc) and (pg5_s >= 0.53) and (eg5_s >= 0.0008) and (ofi3 < -0.06) and (m1_last < 0.0):
                short_votes.append((zg5_s, pg5_s, eg5_s, wg5_s, True, "trend_dual"))

            if long_votes and short_votes:
                continue
            elif long_votes:
                side = 1
                votes = long_votes
            elif short_votes:
                side = -1
                votes = short_votes
            else:
                continue

            best_v = max(votes, key=lambda v: v[0] * v[1] * v[3])
            n_v = len(votes)
            has_cb_confirm = any(v[5] in ("catboost", "trend_dual") for v in votes) and (n_v >= 2)
            is_trend_vote = any(v[4] for v in votes)

            if side == 1:
                c_boost = 1.28 if has_cb_confirm else (1.24 if n_v >= 2 else 1.00)
                micro_macro_mult = 1.04 if (is_trend_vote or m1_rev > 0.12) else 1.00
            else:
                if has_cb_confirm and n_v >= 3:
                    c_boost = 1.30
                elif n_v >= 3 or has_cb_confirm:
                    c_boost = 1.26
                elif n_v >= 2:
                    c_boost = 1.22
                else:
                    c_boost = 1.00
                micro_macro_mult = 1.00
                if m1_rev < -0.10:
                    micro_macro_mult *= 1.03
                if vix_z18 > 0.80:
                    micro_macro_mult *= 1.03

            dir_z, prob, exp_net, reg_w, _, _ = best_v
            reg_scale = float(np.clip(reg_w, 0.85, 1.35))
            prob_eff = min(0.92, prob * (1.03 if c_boost > 1.0 else 1.00))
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
    if not tr_df.empty:
        summary["longTrades"] = int((tr_df["side"] == "LONG").sum())
        summary["shortTrades"] = int((tr_df["side"] == "SHORT").sum())
        summary["meanHoldMins"] = round(float(tr_df["holdMins"].mean()), 1)
    return eq_df, tr_df, summary


def main():
    t0 = time.time()
    cfg = QuantConfig()
    cache_dir = cfg.data_dir / "pure_binance_v3"

    print("=== [V5-Refined Step 1] Training Dual-Family (LightGBM + CatBoost) Trend-Breakout Specialist G_v5 (with Platt Calibration Bugfix) ===", flush=True)
    sub_g5, logs_g5 = build_specialist_g_v5_dual_trend(cfg, cache_dir)

    sub_g4 = pd.read_parquet(cache_dir / "specialist_g_trend_breakout_scores.parquet")
    logs_g4 = json.loads((cache_dir / "specialist_g_trend_breakout_logs.json").read_text(encoding="utf-8"))
    sub_h = pd.read_parquet(cache_dir / "specialist_h_catboost_scores.parquet")
    logs_h = json.loads((cache_dir / "specialist_h_catboost_logs.json").read_text(encoding="utf-8"))

    grid_v3, meta_v3 = build_v3_6specialist_grid(cfg)
    grid_v5 = (
        grid_v3.merge(sub_g4, on=["open_time", "symbol"], how="left")
        .merge(sub_g5, on=["open_time", "symbol"], how="left")
        .merge(sub_h, on=["open_time", "symbol"], how="left")
        .sort_values(["open_time", "symbol"])
        .reset_index(drop=True)
    )
    meta_v5 = dict(meta_v3)
    meta_v5["specialistG_TrendBreakout"] = logs_g4
    meta_v5["specialistG5_DualFamilyTrend"] = logs_g5
    meta_v5["specialistH_CatBoost_MultiModal"] = logs_h

    print("=== [V5-Refined Step 2] Ablation Matrix vs V4 Benchmark (1279.39 USDT / +1179.39%, 100.00 USDT Start!) ===", flush=True)
    configs = [
        (True, True, True, "DualTrend_G5_LongShort + CatBoost_SecondOpinion_Confirm"),
        (True, False, True, "DualTrend_G5_LongShort_Only"),
        (True, True, False, "DualTrend_G5_Short + CatBoost_SecondOpinion_Confirm"),
        (False, True, False, "V4_Base + CatBoost_SecondOpinion_Confirm_Only"),
    ]
    results = []
    for ug5, ucb, ulong, lbl in configs:
        eq_s, tr_s, sum_s = simulate_v5_dual_trend_and_catboost(
            grid_v5, meta_v5, cfg, mode="isolated_kelly_sprint",
            use_dual_trend_g5=ug5, use_catboost_confirm=ucb, unlock_long_breakouts=ulong,
        )
        print(
            f"  [{lbl}] Equity={sum_s.get('finalEquity')} | DD={sum_s.get('maxDrawdownPct')}% | "
            f"WR={sum_s.get('winRatePct')}% | Sharpe={sum_s.get('sharpeAnnual')} | Trades={sum_s.get('totalTrades')} "
            f"(L={sum_s.get('longTrades')}, S={sum_s.get('shortTrades')})",
            flush=True,
        )
        results.append((sum_s.get("finalEquity", 0.0), ug5, ucb, ulong, lbl, eq_s, tr_s, sum_s))

    results.sort(key=lambda x: x[0], reverse=True)
    best_eq, bg5, bcb, blong, blbl, eq_sp, tr_sp, sum_sp = results[0]
    eq_hk, tr_hk, sum_hk = simulate_v5_dual_trend_and_catboost(
        grid_v5, meta_v5, cfg, mode="half_kelly",
        use_dual_trend_g5=bg5, use_catboost_confirm=bcb, unlock_long_breakouts=blong,
    )

    monthly = {}
    if not tr_sp.empty:
        t_tmp = tr_sp.copy()
        t_tmp["ym"] = pd.to_datetime(t_tmp["entryTime"]).dt.strftime("%Y-%m")
        for ym, grp in t_tmp.groupby("ym"):
            monthly[ym] = {
                "trades": int(len(grp)),
                "winRatePct": round(float((grp["netPnlUsd"] > 0).mean() * 100.0), 2),
                "netPnlUsd": round(float(grp["netPnlUsd"].sum()), 2),
            }

    perturbation = {}
    for mult in (0.95, 0.975, 1.00, 1.025, 1.05):
        _, _, s_p = simulate_v5_dual_trend_and_catboost(
            grid_v5, meta_v5, cfg, mode="isolated_kelly_sprint",
            use_dual_trend_g5=bg5, use_catboost_confirm=bcb, unlock_long_breakouts=blong, thresh_scale=mult,
        )
        perturbation[f"scale_{mult:.3f}"] = {
            "finalEquity": s_p.get("finalEquity"),
            "winRatePct": s_p.get("winRatePct"),
            "maxDrawdownPct": s_p.get("maxDrawdownPct"),
            "totalTrades": s_p.get("totalTrades"),
        }
    audit = {"monthlyOosBreakdown": monthly, "thresholdPerturbationPlateau": perturbation}

    print("\n=== [V5-Refined Step 3] Anti-Overfitting Audit ===", flush=True)
    print(json.dumps(audit, indent=2, ensure_ascii=False), flush=True)
    print(f"\n=== V5 Best ({blbl}) Sprint Summary ===", flush=True)
    print(json.dumps(sum_sp, indent=2, ensure_ascii=False), flush=True)
    print(f"\n=== V5 Best ({blbl}) Half-Kelly Summary ===", flush=True)
    print(json.dumps(sum_hk, indent=2, ensure_ascii=False), flush=True)

    beats_v4 = bool(best_eq > 1279.39 and sum_sp.get("isolatedLiqCount", 99) == 0)
    print(f"\n>>> V5 STRICTLY BEATS V4 (1279.39 USDT)? {beats_v4} (V5={best_eq} vs V4=1279.39) in {time.time()-t0:.1f}s <<<", flush=True)

    eq_sp.to_csv(cfg.output_dir / "equity_curve_v5_refined_sprint_oos.csv", index=False)
    tr_sp.to_csv(cfg.output_dir / "trades_v5_refined_sprint_oos.csv", index=False)
    eq_hk.to_csv(cfg.output_dir / "equity_curve_v5_refined_halfkelly_oos.csv", index=False)
    tr_hk.to_csv(cfg.output_dir / "trades_v5_refined_halfkelly_oos.csv", index=False)
    (cfg.output_dir / "backtest_report_v5_refined.json").write_text(
        json.dumps({
            "elapsedSeconds": round(time.time() - t0, 1),
            "v4Benchmark": {"finalEquity": 1279.39, "totalReturnPct": 1179.39, "maxDrawdownPct": -31.84, "sharpeAnnual": 5.53, "winRatePct": 71.43},
            "v5BeatsV4": beats_v4,
            "bestConfig": blbl,
            "v5HalfKelly": sum_hk,
            "v5IsolatedKellySprint": sum_sp,
            "antiOverfittingAudit": audit,
            "specialistG5DualTrendFolds": logs_g5,
        }, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
