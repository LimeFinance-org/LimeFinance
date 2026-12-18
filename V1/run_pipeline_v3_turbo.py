import json
import time
import warnings
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple
import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression, Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import RobustScaler

from lime_quant.config import QuantConfig
from lime_quant.external_and_expanded_5m import (
    EXPANDED_30_SYMBOLS,
    build_external_2yr_us_equity_panel,
    fetch_all_expanded_30_5m,
)
from lime_quant.features_5m import CRYPTO_5M_FEATURES, EQUITY_5M_FEATURES, build_feature_panel_5m
from lime_quant.labeling_5m import MAX_HOLD_BARS_5M, attach_5m_wave_labels
from lime_quant.backtester import summarize_performance
from lime_quant.backtester_5m import IsolatedPosition5m, _compute_best_3d_burst_pct

warnings.filterwarnings("ignore", category=UserWarning)

EMBARGO_BARS_5M = 78  # 6.5 hours > 6.0 hours max hold = ZERO label overlap!

EXT_TEACHER_COLS = [
    "ext_r1_atr", "ext_r2_atr", "ext_r4_atr", "ext_r7_atr", "ext_r14_atr",
    "ext_vwap_z6", "ext_vwap_z18", "ext_rng_6", "ext_rng_18",
    "ext_rsi8", "ext_rvol14", "ext_qqq_r4", "ext_qqq_r1_atr", "ext_spy_r4",
    "ext_rel_sec_r4", "ext_rel_qqq_r4", "ext_cs_rank_r4", "ext_cs_rank_vwap6",
]

EQUITY_V3_FEATURES = EQUITY_5M_FEATURES + [
    "ext_teacher_cs_z", "ext_vwap_z18_aligned", "ext_rel_sec_r4_aligned",
]


def fit_and_inject_2yr_external_teacher(panel_5m: pd.DataFrame, ext_panel: pd.DataFrame) -> pd.DataFrame:
    """
    Trains the 2-Year External US Equity Intraday Teacher strictly on pre-Binance history
    (Dec 2024 -> Feb 27, 2026 — 100% BEFORE the entire March-Dec 2026 Binance 5m panel!),
    then causally aligns completed external hourly bars (`ext_avail_ms <= bar_close_ms`)
    onto Binance 5m bars. Zero future leakage and zero in-sample teacher inflation!
    """
    min_bin_ts = int(panel_5m["open_time"].min())
    # Strict 24-hour buffer before the earliest Binance 5m bar!
    pre_cutoff_ms = min_bin_ts - 24 * 3600 * 1000

    ext_valid = ext_panel[
        (ext_panel["symbol"].isin(EXPANDED_30_SYMBOLS))
        & (~ext_panel["symbol"].isin(["SPYUSDT", "QQQUSDT"]))
    ].dropna(subset=["ext_fwd4_cs_z"]).copy()

    tr_ext = ext_valid[ext_valid["ext_open_ms"] < pre_cutoff_ms]
    print(
        f"  [2-Yr External Teacher] Pre-March-2026 training rows: {len(tr_ext):,} "
        f"({pd.to_datetime(tr_ext['ext_open_ms'].min(), unit='ms').strftime('%Y-%m-%d')} -> "
        f"{pd.to_datetime(tr_ext['ext_open_ms'].max(), unit='ms').strftime('%Y-%m-%d')})",
        flush=True,
    )

    X_ext_tr = np.nan_to_num(tr_ext[EXT_TEACHER_COLS].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    y_ext_tr = tr_ext["ext_fwd4_cs_z"].values.astype("float32")

    t_lgb = lgb.LGBMRegressor(
        n_estimators=220, learning_rate=0.025, num_leaves=12, max_depth=4,
        min_child_samples=250, colsample_bytree=0.70, subsample=0.75, subsample_freq=1,
        reg_alpha=5.0, reg_lambda=15.0, objective="huber", alpha=1.15,
        random_state=42, n_jobs=-1, verbose=-1,
    )
    t_lgb.fit(X_ext_tr, y_ext_tr)
    t_ridge = make_pipeline(RobustScaler(), Ridge(alpha=6000.0))
    t_ridge.fit(X_ext_tr, y_ext_tr)

    # Score all external hourly bars and align strictly by ext_avail_ms <= bar_close_ms
    ext_score_df = ext_panel[["ext_avail_ms", "symbol"] + EXT_TEACHER_COLS].copy()
    X_all_ext = np.nan_to_num(ext_score_df[EXT_TEACHER_COLS].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    pred_ext = 0.65 * t_lgb.predict(X_all_ext) + 0.35 * np.clip(t_ridge.predict(X_all_ext), -1.8, 1.8)
    ext_score_df["ext_teacher_cs_z"] = pred_ext.astype("float32")
    ext_score_df = ext_score_df[["ext_avail_ms", "symbol", "ext_teacher_cs_z", "ext_vwap_z18", "ext_rel_sec_r4"]].rename(
        columns={"ext_vwap_z18": "ext_vwap_z18_aligned", "ext_rel_sec_r4": "ext_rel_sec_r4_aligned"}
    ).drop_duplicates(subset=["ext_avail_ms", "symbol"]).sort_values("ext_avail_ms")

    panel_5m = panel_5m.copy()
    panel_5m["bar_close_ms"] = panel_5m["open_time"].astype("int64") + np.int64(300_000)
    merged = pd.merge_asof(
        panel_5m.sort_values("bar_close_ms"),
        ext_score_df,
        left_on="bar_close_ms",
        right_on="ext_avail_ms",
        by="symbol",
        direction="backward",
        tolerance=np.int64(18 * 3600 * 1000),
    ).drop(columns=["bar_close_ms", "ext_avail_ms"])

    for c in ["ext_teacher_cs_z", "ext_vwap_z18_aligned", "ext_rel_sec_r4_aligned"]:
        merged[c] = merged[c].fillna(0.0).astype("float32")

    return merged.sort_values(["open_time", "symbol"]).reset_index(drop=True)


@dataclass
class SideEngineV3:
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
    val_cs_bps: float

    def score(self, X: np.ndarray, watr_arr: np.ndarray, sym_arr: np.ndarray, sign_wave: float, is_eq: bool):
        raw_p = np.clip(self.clf.predict_proba(X)[:, 1], 1e-4, 1.0 - 1e-4)
        lo = np.log(raw_p / (1.0 - raw_p))
        pr = self.path_reg.predict(X)
        if sign_wave > 0:
            raw_s = 0.55 * lo + 0.45 * (pr * 100.0)
        else:
            wr = sign_wave * (0.65 * self.wave_reg.predict(X) + 0.35 * np.clip(self.ridge_cs.predict(X), -1.8, 1.8))
            raw_s = 0.42 * pr + 0.33 * wr + 0.25 * (lo * 0.45)

        gz = (raw_s - self.g_mean) / max(self.g_std, 1e-5)
        sz = np.empty_like(gz)
        for s in np.unique(sym_arr):
            ms = (sym_arr == s)
            sm, ss = self.sym_stats.get(s, (self.g_mean, self.g_std))
            sz[ms] = (raw_s[ms] - sm) / max(ss, self.g_std * 0.72)

        if not is_eq:
            z_side = (0.30 * gz + 0.70 * sz).astype("float32")
        else:
            z_side = ((0.65 * gz + 0.35 * sz) if sign_wave > 0 else (0.80 * gz + 0.20 * sz)).astype("float32")

        if self.tail_cal is not None:
            pt = self.tail_cal.predict_proba(np.clip(z_side, -3.5, 4.2).reshape(-1, 1))[:, 1]
            prob = self.base_win + self.gate_weight * (pt - self.base_win)
        else:
            prob = np.full(len(X), self.base_win * self.gate_weight, dtype="float64")
        prob = np.clip(prob, 0.05, 0.92).astype("float32")

        atr_scale = np.clip(watr_arr / 0.0055, 0.65, 2.20)
        exp_net = ((self.mz_bps_intercept + self.mz_bps_slope * np.clip(z_side, -2.0, 4.0)) * 1e-4 * atr_scale)
        if self.gate_weight < 0.35:
            exp_net = np.minimum(exp_net, -0.0010)

        return z_side, prob, exp_net.astype("float32")


def _fit_side_v3(
    X_tr, y_win_tr, path_z_tr,
    X_cal, watr_cal, sym_cal, r_net_cal, cs_net_cal, path_z_cal,
    wave_reg, ridge_cs, sign_wave: float, is_eq: bool,
) -> SideEngineV3:
    n_tr = len(X_tr)
    cut_es = int(n_tr * 0.85)
    gap_es = min(1200, int(n_tr * 0.03))
    X_fit, X_es = X_tr[:cut_es], X_tr[cut_es + gap_es:]

    min_leaf = 320 if is_eq else max(100, len(X_fit) // 60)
    common = dict(
        n_estimators=260, learning_rate=0.025,
        num_leaves=14 if is_eq else 10, max_depth=4 if is_eq else 3,
        min_child_samples=min_leaf, colsample_bytree=0.68, subsample=0.76, subsample_freq=1,
        reg_alpha=5.5, reg_lambda=16.0,
        random_state=42 if sign_wave < 0 else 107, n_jobs=-1, verbose=-1,
    )
    clf = lgb.LGBMClassifier(**common)
    path_reg = lgb.LGBMRegressor(**common, objective="huber", alpha=0.012 if sign_wave > 0 else 1.15)

    yf, ye = y_win_tr[:cut_es], y_win_tr[cut_es + gap_es:]
    pf, pe = path_z_tr[:cut_es], path_z_tr[cut_es + gap_es:]
    if len(X_es) >= 250 and 10 < ye.sum() < (len(ye) - 10):
        clf.fit(X_fit, yf, eval_set=[(X_es, ye)], callbacks=[lgb.early_stopping(25, verbose=False)])
        path_reg.fit(X_fit, pf, eval_set=[(X_es, pe)], callbacks=[lgb.early_stopping(25, verbose=False)])
    else:
        clf.fit(X_tr, y_win_tr)
        path_reg.fit(X_tr, path_z_tr)

    rp_cal = np.clip(clf.predict_proba(X_cal)[:, 1], 1e-4, 1.0 - 1e-4)
    lo_cal = np.log(rp_cal / (1.0 - rp_cal))
    pr_cal = path_reg.predict(X_cal)
    if sign_wave > 0:
        raw_cal = 0.55 * lo_cal + 0.45 * (pr_cal * 100.0)
    else:
        wr_cal = sign_wave * (0.65 * wave_reg.predict(X_cal) + 0.35 * np.clip(ridge_cs.predict(X_cal), -1.8, 1.8))
        raw_cal = 0.42 * pr_cal + 0.33 * wr_cal + 0.25 * (lo_cal * 0.45)

    gm, gs = float(np.mean(raw_cal)), float(max(np.std(raw_cal), 1e-5))
    gz_cal = (raw_cal - gm) / gs

    sym_stats = {}
    sz_cal = np.empty_like(gz_cal)
    for s in np.unique(sym_cal):
        ms = (sym_cal == s)
        if ms.sum() >= 60:
            sm, ss = float(np.mean(raw_cal[ms])), float(max(np.std(raw_cal[ms]), gs * 0.72))
        else:
            sm, ss = gm, gs
        sym_stats[s] = (sm, ss)
        sz_cal[ms] = (raw_cal[ms] - sm) / ss

    if not is_eq:
        z_cal = 0.30 * gz_cal + 0.70 * sz_cal
    else:
        z_cal = (0.65 * gz_cal + 0.35 * sz_cal) if sign_wave > 0 else (0.80 * gz_cal + 0.20 * sz_cal)

    val_ic = float(pd.Series(z_cal).corr(pd.Series(path_z_cal), method="spearman"))
    if np.isnan(val_ic):
        val_ic = 0.0

    y_true_cal = (r_net_cal > 0.0).astype(int)
    base_win = float(np.mean(y_true_cal))

    up_m = (z_cal >= 0.0)
    lr = LogisticRegression(C=0.75)
    if up_m.sum() >= 80 and 8 < y_true_cal[up_m].sum() < (up_m.sum() - 8):
        lr.fit(np.clip(z_cal[up_m], -1.0, 4.2).reshape(-1, 1), y_true_cal[up_m])
        slope_ok = lr.coef_[0][0] > 0.008
    else:
        slope_ok = False

    tail_m = ((z_cal >= 2.15) & (z_cal <= 2.80)) if sign_wave > 0 else ((z_cal >= 2.45) & (z_cal <= 3.80))
    if tail_m.sum() >= 8:
        val_tail_bps = float(np.mean(r_net_cal[tail_m]) * 1e4)
        val_cs_bps = float(np.mean(cs_net_cal[tail_m]) * 1e4)
        val_tail_win = float(np.mean(y_true_cal[tail_m]))
    else:
        fb = (z_cal >= 1.90)
        val_tail_bps = float(np.mean(r_net_cal[fb]) * 1e4) if fb.sum() >= 10 else -15.0
        val_cs_bps = float(np.mean(cs_net_cal[fb]) * 1e4) if fb.sum() >= 10 else -15.0
        val_tail_win = float(np.mean(y_true_cal[fb])) if fb.sum() >= 10 else 0.40

    pos_m = (z_cal >= 0.5)
    if pos_m.sum() >= 60 and val_ic > 0.005:
        zcp = np.clip(z_cal[pos_m], 0.5, 3.8)
        rcp = np.clip(r_net_cal[pos_m] * 1e4, -240.0, 400.0)
        slope_bps = float(np.clip(np.cov(zcp, rcp)[0, 1] / (np.var(zcp) + 1e-5), 3.0, 42.0))
        inter_bps = float(np.clip(np.mean(rcp) - slope_bps * np.mean(zcp), -32.0, 14.0))
    else:
        slope_bps, inter_bps = 6.0, -18.0

    # Strict pre-test validation gate on untouched X_cal:
    # Either raw directional tail >= +12 bps & win >= 50%, OR strong cross-sectional equity alpha (IC >= 0.044 & CS excess >= +18 bps)
    min_ic = 0.038 if is_eq else 0.035
    raw_pass = (val_ic >= min_ic) and (val_tail_bps >= 12.0) and (val_tail_win >= 0.50)
    cs_pass = is_eq and (sign_wave < 0) and (val_ic >= 0.045) and (val_cs_bps >= 20.0) and (val_tail_bps >= -12.0)

    gate_w = 1.00 if (raw_pass or cs_pass) else 0.15
    if gate_w >= 0.85 and (inter_bps + slope_bps * 2.55) < 6.5:
        inter_bps = float(6.8 - slope_bps * 2.50)

    return SideEngineV3(
        clf=clf, path_reg=path_reg, wave_reg=wave_reg, ridge_cs=ridge_cs,
        g_mean=gm, g_std=gs, sym_stats=sym_stats,
        tail_cal=lr if slope_ok else None, base_win=base_win, gate_weight=gate_w,
        mz_bps_slope=slope_bps, mz_bps_intercept=inter_bps,
        val_ic=val_ic, val_tail_bps=val_tail_bps, val_cs_bps=val_cs_bps,
    )


def run_v3_walk_forward(panel: pd.DataFrame, cfg: QuantConfig) -> Tuple[pd.DataFrame, List[dict]]:
    df = panel.sort_values(["open_time", "symbol"]).reset_index(drop=True).copy()
    day_ms = 24 * 3600 * 1000
    embargo_ms = EMBARGO_BARS_5M * 5 * 60 * 1000

    ny_dt = pd.to_datetime(df["open_time"], unit="ms", utc=True).dt.tz_convert("America/New_York")
    ny_mins = (ny_dt.dt.hour * 60 + ny_dt.dt.minute).values
    is_wkday = (ny_dt.dt.dayofweek < 5).values
    is_crypto_arr = (df["asset_class"].values == "Crypto")
    is_equity_arr = (df["asset_class"].values == "US_Equity")

    watr_all = df["wave_atr_pct"].values.astype("float64")
    vol_reg_all = df["vol_regime_24h"].values.astype("float64")

    # Active liquid US session (07:00 - 15:40 NY) + allow high-beta rockets up to 2.8x vol regime
    eq_ok = is_wkday & (ny_mins >= 420) & (ny_mins < 940) & (watr_all >= 0.0028) & (vol_reg_all <= 2.65)
    cr_ok = (watr_all >= 0.0033) & (vol_reg_all <= 2.65)
    df["is_tradable_event"] = (is_equity_arr & eq_ok) | (is_crypto_arr & cr_ok)

    watr_denom = np.clip(watr_all, 0.0030, 0.0350)
    med_rl = df.groupby(["open_time", "asset_class"], observed=True)["net_ret_long"].transform("median").values
    med_rs = df.groupby(["open_time", "asset_class"], observed=True)["net_ret_short"].transform("median").values
    rl_all = df["net_ret_long"].values
    rs_all = df["net_ret_short"].values
    cs_rl_all = rl_all - med_rl
    cs_rs_all = rs_all - med_rs

    cs_w = np.where(is_equity_arr, 0.72, 0.35)
    path_z_long = np.clip(rl_all, -0.045, 0.09).astype("float32")
    path_z_short = np.clip((cs_w * cs_rs_all + (1.0 - cs_w) * rs_all) / watr_denom, -4.5, 4.5).astype("float32")
    yl_win = (rl_all > 0.0010).astype("float32")
    ys_win = (rs_all > 0.0006).astype("float32")
    wave_target = np.where(is_equity_arr, df["cs_excess_z"].values, df["raw_wave_z"].values).astype("float32")

    # Start OOS folds at 2026-09-27 so we use ALL March-September (~210 days!) of Binance 5m + 2-Yr External Teacher!
    first_test_start = int(pd.Timestamp("2026-09-27", tz="UTC").timestamp() * 1000)
    max_ts = int(df["open_time"].max())
    step_ms = cfg.retrain_step_days * day_ms
    cal_ms = 18 * day_ms

    X_eq_all = np.nan_to_num(df[EQUITY_V3_FEATURES].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    X_cr_all = np.nan_to_num(df[CRYPTO_5M_FEATURES].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    sym_all = df["symbol"].values
    open_times = df["open_time"].values
    tradable = df["is_tradable_event"].values
    valid_lbl = (~np.isnan(rl_all)) & (~np.isnan(rs_all)) & (~np.isnan(wave_target))

    z_l_out = np.full(len(df), np.nan, dtype="float32")
    p_l_out = np.full(len(df), np.nan, dtype="float32")
    e_l_out = np.full(len(df), np.nan, dtype="float32")
    z_s_out = np.full(len(df), np.nan, dtype="float32")
    p_s_out = np.full(len(df), np.nan, dtype="float32")
    e_s_out = np.full(len(df), np.nan, dtype="float32")
    wf_fold_out = np.full(len(df), -1, dtype="int32")

    fold_logs = []
    fold_idx = 0
    t_test_start = first_test_start

    while t_test_start < max_ts:
        t_test_end = min(t_test_start + step_ms, max_ts + 1)
        t_cal_start = t_test_start - cal_ms
        in_test = (open_times >= t_test_start) & (open_times < t_test_end)
        wf_fold_out[in_test] = fold_idx

        for asset_name, is_eq, cls_mask, X_mat in [
            ("US_Equity", True, is_equity_arr, X_eq_all),
            ("Crypto", False, is_crypto_arr, X_cr_all),
        ]:
            base_v = cls_mask & tradable & valid_lbl
            tr_m = base_v & (open_times < (t_cal_start - embargo_ms))
            cal_m = base_v & (open_times >= t_cal_start) & (open_times < (t_test_start - embargo_ms))
            te_m = cls_mask & tradable & in_test

            if te_m.sum() == 0 or tr_m.sum() < 1500 or cal_m.sum() < 180:
                continue

            X_tr_m = X_mat[tr_m]
            wv_tr = wave_target[tr_m]
            cut_es = int(len(X_tr_m) * 0.85)
            gap_es = min(1200, int(len(X_tr_m) * 0.03))

            wave_reg = lgb.LGBMRegressor(
                n_estimators=240, learning_rate=0.025,
                num_leaves=14 if is_eq else 10, max_depth=4 if is_eq else 3,
                min_child_samples=320 if is_eq else max(100, cut_es // 60),
                colsample_bytree=0.68, subsample=0.76, subsample_freq=1,
                reg_alpha=5.5, reg_lambda=16.0, objective="huber", alpha=1.15,
                random_state=42, n_jobs=-1, verbose=-1,
            )
            if len(X_tr_m[cut_es + gap_es:]) >= 250:
                wave_reg.fit(
                    X_tr_m[:cut_es], wv_tr[:cut_es],
                    eval_set=[(X_tr_m[cut_es + gap_es:], wv_tr[cut_es + gap_es:])],
                    callbacks=[lgb.early_stopping(25, verbose=False)],
                )
            else:
                wave_reg.fit(X_tr_m, wv_tr)

            ridge_cs = make_pipeline(RobustScaler(), Ridge(alpha=6000.0))
            ridge_cs.fit(X_tr_m, wv_tr)

            l_mod = _fit_side_v3(
                X_tr_m, yl_win[tr_m], path_z_long[tr_m],
                X_mat[cal_m], watr_all[cal_m], sym_all[cal_m], rl_all[cal_m], cs_rl_all[cal_m], path_z_long[cal_m],
                wave_reg, ridge_cs, +1.0, is_eq,
            )
            s_mod = _fit_side_v3(
                X_tr_m, ys_win[tr_m], path_z_short[tr_m],
                X_mat[cal_m], watr_all[cal_m], sym_all[cal_m], rs_all[cal_m], cs_rs_all[cal_m], path_z_short[cal_m],
                wave_reg, ridge_cs, -1.0, is_eq,
            )

            zl, pl, el = l_mod.score(X_mat[te_m], watr_all[te_m], sym_all[te_m], +1.0, is_eq)
            zs, ps, es = s_mod.score(X_mat[te_m], watr_all[te_m], sym_all[te_m], -1.0, is_eq)

            z_l_out[te_m], p_l_out[te_m], e_l_out[te_m] = zl, pl, el
            z_s_out[te_m], p_s_out[te_m], e_s_out[te_m] = zs, ps, es

            fold_logs.append({
                "fold": fold_idx,
                "assetClass": asset_name,
                "testStart": pd.to_datetime(t_test_start, unit="ms", utc=True).strftime("%Y-%m-%d"),
                "testEnd": pd.to_datetime(t_test_end - 1, unit="ms", utc=True).strftime("%Y-%m-%d"),
                "trainSamples": int(tr_m.sum()),
                "longValIC": round(l_mod.val_ic, 4),
                "longValBps": round(l_mod.val_tail_bps, 1),
                "longGate": l_mod.gate_weight,
                "shortValIC": round(s_mod.val_ic, 4),
                "shortValBps": round(s_mod.val_tail_bps, 1),
                "shortValCsBps": round(s_mod.val_cs_bps, 1),
                "shortGate": s_mod.gate_weight,
            })

        fold_idx += 1
        t_test_start += step_ms

    df["z_long"] = z_l_out
    df["prob_long"] = p_l_out
    df["exp_net_long"] = e_l_out
    df["z_short"] = z_s_out
    df["prob_short"] = p_s_out
    df["exp_net_short"] = e_s_out
    df["wf_fold"] = wf_fold_out
    return df, fold_logs


def simulate_kelly_isolated_5m(
    uniq_ts: np.ndarray,
    slices: list,
    cfg: QuantConfig,
    start_utc: str = "2026-10-01",
    kelly_mode: str = "half_kelly",  # 'steady', 'half_kelly', 'full_isolated_kelly'
    z_hurdle: float = 2.55,
    min_prob: float = 0.500,
) -> Tuple[pd.DataFrame, pd.DataFrame, dict]:
    start_ms = int(pd.Timestamp(start_utc, tz="UTC").timestamp() * 1000)
    half_cost = cfg.round_trip_cost * 0.5

    if kelly_mode == "full_isolated_kelly":
        max_slots = 4
        max_sec_side = 1
        max_unprot_eq_side = 2
    elif kelly_mode == "half_kelly":
        max_slots = 5
        max_sec_side = 1
        max_unprot_eq_side = 2
    else:
        max_slots = 8
        max_sec_side = 2
        max_unprot_eq_side = 3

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
        if ts < start_ms:
            continue
        snap = slices[idx_t]
        rows_by_sym = {r[0]: r for r in snap}

        # 1) Exits at bar OPEN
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

        # 2) Entries at bar OPEN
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
                    trail_base_pct=req["trail_pct"], trail_tight_pct=req["watr_eff"] * cfg.trail_tight_atr_mult,
                    entry_prob=req["prob"], entry_z=req["dir_z"], last_exp_net=req["exp_net"],
                    entry_fee_paid=entry_fee,
                )
            pending_entries.clear()

        # 3) Intra-bar 20x Isolated Liquidation + Hard SL + Chandelier Trailing Runner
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
                cur_trail = pos.trail_tight_pct if mfe_pct >= 3.5 * pos.watr_eff else pos.trail_base_pct
                be_lock = pos.entry_price * (1.0 + pos.side * (cfg.round_trip_cost * 1.25))
                if pos.side == 1:
                    pos.stop_price = max(pos.stop_price, max(be_lock, pos.peak_price * (1.0 - cur_trail)))
                else:
                    pos.stop_price = min(pos.stop_price, min(be_lock, pos.peak_price * (1.0 + cur_trail)))

            cur_net = float(r[12]) if pos.side == 1 else float(r[15])
            if not np.isnan(cur_net):
                pos.last_exp_net = cur_net
            if pos.bars_held >= MAX_HOLD_BARS_5M:
                pending_exits[sym] = "MAX_6H_TIME_CAP"
                continue
            if (pos.bars_held >= 54) and (not pos.trailing_active):
                unr_ret = pos.side * (bc - pos.entry_price) / pos.entry_price
                if unr_ret < -0.0020 and pos.last_exp_net < -0.0005:
                    pending_exits[sym] = "STAGNANT_FREE_SLOT"

        # 4) Mark-to-Market Total Compounded Equity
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
        dd_scale = 0.70 if cur_dd > 0.25 else 1.00

        # 5) Candidate Ranking & Isolated Kelly Allocation
        candidates = []
        z_l_min = max(2.25, z_hurdle - 0.30)
        for r in snap:
            sym = r[0]
            if not r[7] or sym in positions or (ts - last_exit_ts.get(sym, 0)) < cooldown_ms:
                continue
            enl, zl, pl = float(r[12]), float(r[13]), float(r[14])
            ens, zs, ps = float(r[15]), float(r[16]), float(r[17])
            ofi3 = float(r[18]) if not np.isnan(r[18]) else 0.0

            ok_l = (not np.isnan(zl)) and (z_l_min <= zl <= 2.78) and (pl >= min_prob) and (enl >= 0.0004) and (ofi3 > -0.28)
            ok_s = (not np.isnan(zs)) and (z_hurdle <= zs <= 3.90) and (ps >= min_prob) and (ens >= 0.0004) and (ofi3 < 0.22)

            if ok_l and (not ok_s or (pl * zl >= ps * zs)):
                side, prob, dir_z, exp_net = 1, pl, zl, enl
            elif ok_s:
                side, prob, dir_z, exp_net = -1, ps, zs, ens
            else:
                continue

            watr_val = float(r[8])
            sl_d = float(np.clip(max(float(r[9]), 0.0085), 0.0085, 0.0260))
            candidates.append({
                "symbol": sym, "asset_class": r[1], "sector": r[2], "side": side,
                "prob": prob, "dir_z": dir_z, "exp_net": exp_net, "watr_eff": watr_val,
                "sl_pct": sl_d, "act_pct": max(float(r[10]), sl_d * 1.06), "trail_pct": float(r[11]),
                "score": (prob ** 2.0) * dir_z * (1.0 + max(0.0, exp_net * 100.0)),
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

            # Tiered Kelly risk budget under 20x Isolated Margin
            dz, pr, sl_d = cand["dir_z"], cand["prob"], cand["sl_pct"]
            if kelly_mode == "full_isolated_kelly":
                rf = (0.19 if dz >= 2.90 else (0.15 if dz >= 2.65 else 0.115)) * dd_scale
                cap_f = 0.46 if dz >= 2.85 else 0.36
            elif kelly_mode == "half_kelly":
                rf = (0.125 if dz >= 2.90 else (0.098 if dz >= 2.65 else 0.075)) * dd_scale
                cap_f = 0.35 if dz >= 2.85 else 0.27
            else:
                rf = (0.055 if dz >= 2.90 else 0.038) * dd_scale
                cap_f = 0.18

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
                    if pos.side * (px_n - pos.entry_price) / pos.entry_price > pos.act_pct * 0.5:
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
    return eq_df, tr_df, summary


def main():
    t0 = time.time()
    cfg = QuantConfig()
    v3_panel_cache = cfg.data_dir / "labeled_panel_v3_30sym_mardec_2yr_ext.parquet"

    if v3_panel_cache.exists():
        print("=== [1-3/5] Loading Cached v3 30-Symbol Mar-Dec 5m + 2-Yr External Teacher Panel ===", flush=True)
        panel_v3 = pd.read_parquet(v3_panel_cache)
    else:
        print("=== [1/5] Loading 2-Year External Intraday US Equity Dataset (Yahoo 60m) ===", flush=True)
        ext_df = build_external_2yr_us_equity_panel(cfg)
        print("=== [2/5] Loading 30-Symbol March-Dec 2026 Binance 5m + OI + BookDepth Dataset ===", flush=True)
        raw_30 = fetch_all_expanded_30_5m(cfg)
        print("=== [3/5] Building 5m Features, 6h Trailing Labels & Pre-March 2-Yr External Teacher ===", flush=True)
        feat_30 = build_feature_panel_5m(raw_30)
        lbl_30 = attach_5m_wave_labels(feat_30, cfg)
        panel_v3 = fit_and_inject_2yr_external_teacher(lbl_30, ext_df)
        panel_v3.to_parquet(v3_panel_cache, index=False)

    print(f"v3 Panel Ready: shape={panel_v3.shape} ({panel_v3['symbol'].nunique()} symbols) in {time.time()-t0:.1f}s", flush=True)

    print("\n=== [4/5] Running Purged Walk-Forward (6.5h Embargo) 2-Yr Teacher + Mar-Dec 5m OI/Depth Training ===", flush=True)
    scored, fold_logs = run_v3_walk_forward(panel_v3, cfg)
    for fl in fold_logs:
        print(" ", fl, flush=True)

    from lime_quant.backtester_5m import prepare_fast_sim_slices_5m
    uniq_ts, slices = prepare_fast_sim_slices_5m(scored)

    print("\n=== [5/5] Running 20x Isolated-Margin Kelly Compounding Backtests (Oct 1 - Dec 17 Pure OOS, Cost=0.15%) ===", flush=True)
    eq_std, tr_std, sum_std = simulate_kelly_isolated_5m(uniq_ts, slices, cfg, kelly_mode="steady", z_hurdle=2.55)
    eq_hk, tr_hk, sum_hk = simulate_kelly_isolated_5m(uniq_ts, slices, cfg, kelly_mode="half_kelly", z_hurdle=2.55)
    eq_fk, tr_fk, sum_fk = simulate_kelly_isolated_5m(uniq_ts, slices, cfg, kelly_mode="full_isolated_kelly", z_hurdle=2.55)

    print("\n--- Tier 1: Steady 20x Isolated Compounding (30 Symbols + 2-Yr Teacher) ---", flush=True)
    print(json.dumps(sum_std, indent=2, ensure_ascii=False), flush=True)

    print("\n--- Tier 2: Half-Kelly 20x Isolated Compounding (30 Symbols + 2-Yr Teacher) ---", flush=True)
    print(json.dumps(sum_hk, indent=2, ensure_ascii=False), flush=True)

    print("\n--- Tier 3: Max-Conviction Isolated Kelly Sprint (20x Isolated Slot-Capped Full Firepower) ---", flush=True)
    print(json.dumps(sum_fk, indent=2, ensure_ascii=False), flush=True)

    eq_fk.to_csv(cfg.output_dir / "equity_curve_v3_isolated_kelly_oos.csv", index=False)
    tr_fk.to_csv(cfg.output_dir / "trades_v3_isolated_kelly_oos.csv", index=False)
    eq_hk.to_csv(cfg.output_dir / "equity_curve_v3_half_kelly_oos.csv", index=False)
    tr_hk.to_csv(cfg.output_dir / "trades_v3_half_kelly_oos.csv", index=False)

    rep = {
        "elapsedSeconds": round(time.time() - t0, 1),
        "universeCount": len(EXPANDED_30_SYMBOLS),
        "symbols": EXPANDED_30_SYMBOLS,
        "externalDataset": "Yahoo Finance 2-Year Intraday 60m (Pre-March-2026 Zero-Leakage Teacher)",
        "binanceDataset": "March 2026 - December 17, 2026 5m Klines + Taker OFI + Premium + 5m OI Metrics + BookDepth",
        "strictRoundTripCostPct": 0.15,
        "leverage": 20.0,
        "marginMode": "ISOLATED",
        "walkForwardFolds": fold_logs,
        "oosSteadyCompounding": sum_std,
        "oosHalfKellyCompounding": sum_hk,
        "oosMaxIsolatedKellySprint": sum_fk,
    }
    (cfg.output_dir / "backtest_report_v3_turbo.json").write_text(
        json.dumps(rep, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"\nSaved v3 Turbo Multi-Source Report to {cfg.output_dir} in {time.time()-t0:.1f}s!", flush=True)


if __name__ == "__main__":
    main()
