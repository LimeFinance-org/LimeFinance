import warnings
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple
import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression, Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import RobustScaler

from .config import QuantConfig
from .features_5m import CRYPTO_5M_FEATURES, EQUITY_5M_FEATURES

warnings.filterwarnings("ignore", category=UserWarning)

# 6.5-hour purge gap on 5m bars = 78 bars (> 72-bar 6.0-hour max hold = ZERO label overlap!)
EMBARGO_BARS_5M = 78


@dataclass
class AsymmetricSideModel5m:
    clf: lgb.LGBMClassifier
    path_reg: lgb.LGBMRegressor
    wave_reg: lgb.LGBMRegressor
    ridge_cs: object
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

    def score_side(
        self,
        X: np.ndarray,
        watr_arr: np.ndarray,
        sym_arr: np.ndarray,
        sign_wave: float,
        is_equity_flag: bool = True,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        raw_p = np.clip(self.clf.predict_proba(X)[:, 1], 1e-4, 1.0 - 1e-4)
        log_odds = np.log(raw_p / (1.0 - raw_p))
        p_reg = self.path_reg.predict(X)
        if sign_wave > 0:
            # Pure path-aware OI+BookDepth bottom classifier + net-return regressor (no symmetric CS dip-buying contamination!)
            raw_score = 0.55 * log_odds + 0.45 * (p_reg * 100.0)
        else:
            w_reg = sign_wave * (0.65 * self.wave_reg.predict(X) + 0.35 * np.clip(self.ridge_cs.predict(X), -1.8, 1.8))
            raw_score = 0.42 * p_reg + 0.33 * w_reg + 0.25 * (log_odds * 0.45)

        gz = (raw_score - self.g_mean) / max(self.g_std, 1e-5)
        sz = np.empty_like(gz)
        for s in np.unique(sym_arr):
            ms = (sym_arr == s)
            sm, ss = self.sym_stats.get(s, (self.g_mean, self.g_std))
            sz[ms] = (raw_score[ms] - sm) / max(ss, self.g_std * 0.72)

        if not is_equity_flag:
            # 3-coin heterogeneous Crypto basket (BTC, ETH, HYPE): weight symbol-own std 70% so high-vol HYPE doesn't hog 90% of signals
            z_side = (0.30 * gz + 0.70 * sz).astype("float32")
        else:
            z_side = ((0.65 * gz + 0.35 * sz) if sign_wave > 0 else (0.80 * gz + 0.20 * sz)).astype("float32")

        if self.tail_cal is not None:
            p_tail = self.tail_cal.predict_proba(np.clip(z_side, -3.5, 4.2).reshape(-1, 1))[:, 1]
            prob = self.base_win + self.gate_weight * (p_tail - self.base_win)
        else:
            prob = np.full(len(X), self.base_win * self.gate_weight, dtype="float64")
        prob = np.clip(prob, 0.05, 0.90).astype("float32")

        # Expected net return after 0.15% cost (scaled by adaptive wave ATR)
        atr_scale = np.clip(watr_arr / 0.0050, 0.65, 1.85)
        exp_net = ((self.mz_bps_intercept + self.mz_bps_slope * np.clip(z_side, -2.0, 3.8)) * 1e-4 * atr_scale)
        if self.gate_weight < 0.35:
            exp_net = np.minimum(exp_net, -0.0010)

        return z_side, prob, exp_net.astype("float32")


def _fit_one_side_5m(
    X_tr: np.ndarray,
    y_win_tr: np.ndarray,
    path_z_tr: np.ndarray,
    wave_z_tr: np.ndarray,
    X_cal: np.ndarray,
    watr_cal: np.ndarray,
    sym_cal: np.ndarray,
    r_net_cal: np.ndarray,
    path_z_cal: np.ndarray,
    wave_reg: lgb.LGBMRegressor,
    ridge_cs: object,
    sign_wave: float,
    is_equity: bool,
) -> AsymmetricSideModel5m:
    n_tr = len(X_tr)
    cut_es = int(n_tr * 0.84)
    gap_es = min(900, int(n_tr * 0.03))
    X_fit, X_es = X_tr[:cut_es], X_tr[cut_es + gap_es:]

    min_leaf = 260 if is_equity else max(90, len(X_fit) // 55)
    common = dict(
        n_estimators=260,
        learning_rate=0.025,
        num_leaves=12 if is_equity else 10,
        max_depth=4 if is_equity else 3,
        min_child_samples=min_leaf,
        colsample_bytree=0.68,
        subsample=0.76,
        subsample_freq=1,
        reg_alpha=5.0,
        reg_lambda=15.0,
        random_state=42 if sign_wave < 0 else 107,
        n_jobs=-1,
        verbose=-1,
    )

    clf = lgb.LGBMClassifier(**common)
    reg_alpha = 0.012 if sign_wave > 0 else 1.15
    path_reg = lgb.LGBMRegressor(**common, objective="huber", alpha=reg_alpha)

    y_fit, y_es = y_win_tr[:cut_es], y_win_tr[cut_es + gap_es:]
    pz_fit, pz_es = path_z_tr[:cut_es], path_z_tr[cut_es + gap_es:]

    if len(X_es) >= 200 and 8 < y_es.sum() < (len(y_es) - 8):
        clf.fit(X_fit, y_fit, eval_set=[(X_es, y_es)], callbacks=[lgb.early_stopping(25, verbose=False)])
        path_reg.fit(X_fit, pz_fit, eval_set=[(X_es, pz_es)], callbacks=[lgb.early_stopping(25, verbose=False)])
    else:
        clf.fit(X_tr, y_win_tr)
        path_reg.fit(X_tr, path_z_tr)

    # Out-of-fold Calibration & Pre-Test Validation strictly on untouched X_cal!
    raw_p_cal = np.clip(clf.predict_proba(X_cal)[:, 1], 1e-4, 1.0 - 1e-4)
    lo_cal = np.log(raw_p_cal / (1.0 - raw_p_cal))
    pr_cal = path_reg.predict(X_cal)
    if sign_wave > 0:
        raw_cal = 0.55 * lo_cal + 0.45 * (pr_cal * 100.0)
    else:
        wr_cal = sign_wave * (0.65 * wave_reg.predict(X_cal) + 0.35 * np.clip(ridge_cs.predict(X_cal), -1.8, 1.8))
        raw_cal = 0.42 * pr_cal + 0.33 * wr_cal + 0.25 * (lo_cal * 0.45)

    gm = float(np.mean(raw_cal))
    gs = float(max(np.std(raw_cal), 1e-5))
    gz_cal = (raw_cal - gm) / gs

    sym_stats: Dict[str, Tuple[float, float]] = {}
    sz_cal = np.empty_like(gz_cal)
    for s in np.unique(sym_cal):
        ms = (sym_cal == s)
        if ms.sum() >= 60:
            sm = float(np.mean(raw_cal[ms]))
            ss = float(max(np.std(raw_cal[ms]), gs * 0.72))
        else:
            sm, ss = gm, gs
        sym_stats[s] = (sm, ss)
        sz_cal[ms] = (raw_cal[ms] - sm) / ss

    if not is_equity:
        z_cal = 0.30 * gz_cal + 0.70 * sz_cal
    else:
        z_cal = (0.65 * gz_cal + 0.35 * sz_cal) if sign_wave > 0 else (0.80 * gz_cal + 0.20 * sz_cal)
    val_ic = float(pd.Series(z_cal).corr(pd.Series(path_z_cal), method="spearman"))
    if np.isnan(val_ic):
        val_ic = 0.0

    y_true_cal = (r_net_cal > 0.0).astype(int)
    base_win = float(np.mean(y_true_cal))

    # Calibrate win probability on upper-half active candidates (z >= 0.0) so 95% noise doesn't flatten the tail!
    upper_mask = (z_cal >= 0.0)
    lr = LogisticRegression(C=0.75)
    if upper_mask.sum() >= 80 and 8 < y_true_cal[upper_mask].sum() < (upper_mask.sum() - 8):
        lr.fit(np.clip(z_cal[upper_mask], -1.0, 4.2).reshape(-1, 1), y_true_cal[upper_mask])
        slope_ok = lr.coef_[0][0] > 0.008
    else:
        slope_ok = False

    # Evaluate empirical net bps & win-rate in the sniper tail strictly on X_cal
    tail_mask = ((z_cal >= 2.15) & (z_cal <= 2.75)) if sign_wave > 0 else ((z_cal >= 2.45) & (z_cal <= 3.60))
    if tail_mask.sum() >= 8:
        val_tail_bps = float(np.mean(r_net_cal[tail_mask]) * 1e4)
        val_tail_win = float(np.mean(y_true_cal[tail_mask]))
    else:
        fallback_mask = (z_cal >= 1.90)
        val_tail_bps = float(np.mean(r_net_cal[fallback_mask]) * 1e4) if fallback_mask.sum() >= 10 else -12.0
        val_tail_win = float(np.mean(y_true_cal[fallback_mask])) if fallback_mask.sum() >= 10 else 0.40

    # OLS expected net bps calibration in positive signal region
    pos_mask = (z_cal >= 0.5)
    if pos_mask.sum() >= 60 and val_ic > 0.005:
        zc_p = np.clip(z_cal[pos_mask], 0.5, 3.8)
        rc_p = np.clip(r_net_cal[pos_mask] * 1e4, -220.0, 350.0)
        vz = float(np.var(zc_p))
        slope_bps = float(np.clip(np.cov(zc_p, rc_p)[0, 1] / (vz + 1e-5), 2.5, 38.0))
        inter_bps = float(np.clip(np.mean(rc_p) - slope_bps * np.mean(zc_p), -32.0, 12.0))
    else:
        slope_bps = 6.0
        inter_bps = -18.0

    # Unified pre-test positive-expectancy validation gate strictly on untouched X_cal (zero test peeking!):
    # Every asset class and direction must demonstrate strong ranking IC and >= +12 bps net profit (after 0.15% cost)
    min_ic = 0.045 if is_equity else 0.035
    min_req_bps = 12.0
    min_req_win = 0.50

    if val_ic < min_ic or val_tail_bps < min_req_bps or val_tail_win < min_req_win:
        gate_w = 0.15
    else:
        gate_w = 1.00

    if gate_w >= 0.85 and (inter_bps + slope_bps * 2.60) < 6.0:
        inter_bps = float(6.5 - slope_bps * 2.55)

    return AsymmetricSideModel5m(
        clf=clf,
        path_reg=path_reg,
        wave_reg=wave_reg,
        ridge_cs=ridge_cs,
        g_mean=gm,
        g_std=gs,
        sym_stats=sym_stats,
        tail_cal=lr if slope_ok else None,
        base_win=base_win,
        gate_weight=gate_w,
        mz_bps_slope=slope_bps,
        mz_bps_intercept=inter_bps,
        val_ic=val_ic,
        val_tail_bps=val_tail_bps,
        val_tail_win=val_tail_win,
    )


def run_purged_walk_forward_5m(panel: pd.DataFrame, cfg: QuantConfig) -> Tuple[pd.DataFrame, List[dict]]:
    df = panel.sort_values(["open_time", "symbol"]).reset_index(drop=True).copy()
    day_ms = 24 * 3600 * 1000
    embargo_ms = EMBARGO_BARS_5M * 5 * 60 * 1000

    # Restrict US Equity active bars to liquid US pre-open + regular hours (07:00 - 15:40 NY)
    # so 6-hour trades never enter during 4 AM thin quotes or get stranded into 8 PM NY close!
    ny_dt = pd.to_datetime(df["open_time"], unit="ms", utc=True).dt.tz_convert("America/New_York")
    ny_mins = (ny_dt.dt.hour * 60 + ny_dt.dt.minute).values
    is_wkday = (ny_dt.dt.dayofweek < 5).values
    is_crypto_arr = (df["asset_class"].values == "Crypto")
    is_equity_arr = (df["asset_class"].values == "US_Equity")

    watr_all = df["wave_atr_pct"].values.astype("float64")
    vol_reg_all = df["vol_regime_24h"].values.astype("float64")

    eq_session_ok = is_wkday & (ny_mins >= 420) & (ny_mins < 940) & (watr_all >= 0.0028) & (vol_reg_all <= cfg.max_vol_regime_shock)
    cr_session_ok = (watr_all >= 0.0033) & (vol_reg_all <= cfg.max_vol_regime_shock)
    df["is_tradable_event"] = (is_equity_arr & eq_session_ok) | (is_crypto_arr & cr_session_ok)

    # Compute cross-sectionally centered path-aware trailing Sharpe targets at each (open_time, asset_class)
    watr_denom = np.clip(watr_all, 0.0030, 0.0300)
    med_rl = df.groupby(["open_time", "asset_class"], observed=True)["net_ret_long"].transform("median").values
    med_rs = df.groupby(["open_time", "asset_class"], observed=True)["net_ret_short"].transform("median").values
    rl_all = df["net_ret_long"].values
    rs_all = df["net_ret_short"].values

    cs_weight_arr = np.where(is_equity_arr, 0.72, 0.35)
    path_z_long = np.clip(rl_all, -0.04, 0.08).astype("float32")
    path_z_short = np.clip(
        (cs_weight_arr * (rs_all - med_rs) + (1.0 - cs_weight_arr) * rs_all) / watr_denom,
        -4.5, 4.5,
    ).astype("float32")

    yl_win_all = (rl_all > 0.0010).astype("float32")
    ys_win_all = (rs_all > 0.0006).astype("float32")
    wave_target_all = np.where(is_equity_arr, df["cs_excess_z"].values, df["raw_wave_z"].values).astype("float32")

    min_ts = int(df["open_time"].min())
    max_ts = int(df["open_time"].max())

    # 56 days initial train + 18 days responsive regime calibration -> first OOS fold starts ~2026-09-27
    min_train_5m_days = 56
    cal_5m_days = 18
    first_test_start = min_ts + (min_train_5m_days + cal_5m_days) * day_ms
    step_ms = cfg.retrain_step_days * day_ms
    cal_ms = cal_5m_days * day_ms

    X_eq_all = np.nan_to_num(df[EQUITY_5M_FEATURES].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    X_cr_all = np.nan_to_num(df[CRYPTO_5M_FEATURES].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    sym_all = df["symbol"].values
    open_times = df["open_time"].values
    tradable = df["is_tradable_event"].values
    valid_lbl = (~np.isnan(rl_all)) & (~np.isnan(rs_all)) & (~np.isnan(wave_target_all))

    z_l_out = np.full(len(df), np.nan, dtype="float32")
    prob_l_out = np.full(len(df), np.nan, dtype="float32")
    exp_nl_out = np.full(len(df), np.nan, dtype="float32")
    z_s_out = np.full(len(df), np.nan, dtype="float32")
    prob_s_out = np.full(len(df), np.nan, dtype="float32")
    exp_ns_out = np.full(len(df), np.nan, dtype="float32")
    wf_fold_out = np.full(len(df), -1, dtype="int32")

    fold_logs: List[dict] = []
    fold_idx = 0
    t_test_start = first_test_start

    while t_test_start < max_ts:
        t_test_end = min(t_test_start + step_ms, max_ts + 1)
        t_cal_start = t_test_start - cal_ms

        in_test_time = (open_times >= t_test_start) & (open_times < t_test_end)
        wf_fold_out[in_test_time] = fold_idx

        for asset_name, is_eq, cls_mask, X_mat in [
            ("US_Equity", True, is_equity_arr, X_eq_all),
            ("Crypto", False, is_crypto_arr, X_cr_all),
        ]:
            base_valid = cls_mask & tradable & valid_lbl
            tr_mask = base_valid & (open_times < (t_cal_start - embargo_ms))
            cal_mask = base_valid & (open_times >= t_cal_start) & (open_times < (t_test_start - embargo_ms))
            te_mask = cls_mask & tradable & in_test_time

            if te_mask.sum() == 0 or tr_mask.sum() < 1000 or cal_mask.sum() < 180:
                continue

            # Shared cross-sectional / wave backbone for this asset-class fold
            X_tr_m = X_mat[tr_mask]
            wv_tr = wave_target_all[tr_mask]
            n_tr = len(X_tr_m)
            cut_es = int(n_tr * 0.84)
            gap_es = min(900, int(n_tr * 0.03))

            wave_reg = lgb.LGBMRegressor(
                n_estimators=240, learning_rate=0.025,
                num_leaves=12 if is_eq else 10, max_depth=4 if is_eq else 3,
                min_child_samples=260 if is_eq else max(90, cut_es // 55),
                colsample_bytree=0.68, subsample=0.76, subsample_freq=1,
                reg_alpha=5.0, reg_lambda=15.0, objective="huber", alpha=1.15,
                random_state=42, n_jobs=-1, verbose=-1,
            )
            if len(X_tr_m[cut_es + gap_es:]) >= 200:
                wave_reg.fit(
                    X_tr_m[:cut_es], wv_tr[:cut_es],
                    eval_set=[(X_tr_m[cut_es + gap_es:], wv_tr[cut_es + gap_es:])],
                    callbacks=[lgb.early_stopping(25, verbose=False)],
                )
            else:
                wave_reg.fit(X_tr_m, wv_tr)

            ridge_cs = make_pipeline(RobustScaler(), Ridge(alpha=5500.0))
            ridge_cs.fit(X_tr_m, wv_tr)

            long_mod = _fit_one_side_5m(
                X_tr_m, yl_win_all[tr_mask], path_z_long[tr_mask], wv_tr,
                X_mat[cal_mask], watr_all[cal_mask], sym_all[cal_mask],
                rl_all[cal_mask], path_z_long[cal_mask],
                wave_reg, ridge_cs, sign_wave=+1.0, is_equity=is_eq,
            )
            short_mod = _fit_one_side_5m(
                X_tr_m, ys_win_all[tr_mask], path_z_short[tr_mask], wv_tr,
                X_mat[cal_mask], watr_all[cal_mask], sym_all[cal_mask],
                rs_all[cal_mask], path_z_short[cal_mask],
                wave_reg, ridge_cs, sign_wave=-1.0, is_equity=is_eq,
            )

            zl_te, pl_te, enl_te = long_mod.score_side(X_mat[te_mask], watr_all[te_mask], sym_all[te_mask], +1.0, is_eq)
            zs_te, ps_te, ens_te = short_mod.score_side(X_mat[te_mask], watr_all[te_mask], sym_all[te_mask], -1.0, is_eq)

            z_l_out[te_mask] = zl_te
            prob_l_out[te_mask] = pl_te
            exp_nl_out[te_mask] = enl_te
            z_s_out[te_mask] = zs_te
            prob_s_out[te_mask] = ps_te
            exp_ns_out[te_mask] = ens_te

            fold_logs.append({
                "fold": fold_idx,
                "assetClass": asset_name,
                "testStart": pd.to_datetime(t_test_start, unit="ms", utc=True).strftime("%Y-%m-%d"),
                "testEnd": pd.to_datetime(t_test_end - 1, unit="ms", utc=True).strftime("%Y-%m-%d"),
                "trainSamples": int(tr_mask.sum()),
                "longValIC": round(long_mod.val_ic, 4),
                "longValBps": round(long_mod.val_tail_bps, 1),
                "longGate": long_mod.gate_weight,
                "shortValIC": round(short_mod.val_ic, 4),
                "shortValBps": round(short_mod.val_tail_bps, 1),
                "shortGate": short_mod.gate_weight,
            })

        fold_idx += 1
        t_test_start += step_ms

    df["z_long"] = z_l_out
    df["prob_long"] = prob_l_out
    df["exp_net_long"] = exp_nl_out
    df["z_short"] = z_s_out
    df["prob_short"] = prob_s_out
    df["exp_net_short"] = exp_ns_out
    df["wf_fold"] = wf_fold_out
    return df, fold_logs
