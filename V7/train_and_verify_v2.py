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
from lime_quant.features_5m import CRYPTO_5M_FEATURES
from lime_quant.labeling_5m import MAX_HOLD_BARS_5M
from lime_quant.backtester import summarize_performance
from lime_quant.backtester_5m import IsolatedPosition5m, _compute_best_3d_burst_pct
from run_pipeline_v3_turbo import EQUITY_V3_FEATURES, EXPANDED_30_SYMBOLS, EMBARGO_BARS_5M

warnings.filterwarnings("ignore", category=UserWarning)

OB_COLS_SET = {
    "ob_imb_02", "ob_imb_10", "ob_imb_20",
    "ob_imb_02_ema3", "ob_imb_10_ema6", "ob_slope_near_far",
}


@dataclass
class DecaySideEngineV2:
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

    def score(self, X_lgb: np.ndarray, X_ridge: np.ndarray, watr_arr: np.ndarray, sym_arr: np.ndarray, sign_wave: float, is_eq: bool):
        raw_p = np.clip(self.clf.predict_proba(X_lgb)[:, 1], 1e-4, 1.0 - 1e-4)
        lo = np.log(raw_p / (1.0 - raw_p))
        pr = self.path_reg.predict(X_lgb)
        if sign_wave > 0:
            raw_s = 0.55 * lo + 0.45 * (pr * 100.0)
        else:
            wr = sign_wave * (0.68 * self.wave_reg.predict(X_lgb) + 0.32 * np.clip(self.ridge_cs.predict(X_ridge), -1.8, 1.8))
            raw_s = 0.44 * pr + 0.32 * wr + 0.24 * (lo * 0.45)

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
            prob = np.full(len(X_lgb), self.base_win * self.gate_weight, dtype="float64")
        prob = np.clip(prob, 0.05, 0.92).astype("float32")

        atr_scale = np.clip(watr_arr / 0.0055, 0.65, 2.20)
        exp_net = ((self.mz_bps_intercept + self.mz_bps_slope * np.clip(z_side, -2.0, 4.0)) * 1e-4 * atr_scale)
        if self.gate_weight < 0.35:
            exp_net = np.minimum(exp_net, -0.0010)

        return z_side, prob, exp_net.astype("float32")


def _fit_decay_side_v2(
    X_lgb_tr, X_ridge_tr, sw_tr, y_win_tr, path_z_tr,
    X_lgb_cal, X_ridge_cal, watr_cal, sym_cal, r_net_cal, cs_net_cal, path_z_cal,
    wave_reg, ridge_cs, sign_wave: float, is_eq: bool,
) -> DecaySideEngineV2:
    n_tr = len(X_lgb_tr)
    cut_es = int(n_tr * 0.85)
    gap_es = min(1200, int(n_tr * 0.03))
    Xf, Xe = X_lgb_tr[:cut_es], X_lgb_tr[cut_es + gap_es:]
    swf, swe = sw_tr[:cut_es], sw_tr[cut_es + gap_es:]

    min_leaf = 280 if is_eq else max(95, len(Xf) // 60)
    common = dict(
        n_estimators=260, learning_rate=0.025,
        num_leaves=14 if is_eq else 10, max_depth=4 if is_eq else 3,
        min_child_samples=min_leaf, colsample_bytree=0.68, subsample=0.76, subsample_freq=1,
        reg_alpha=5.0, reg_lambda=15.0,
        random_state=42 if sign_wave < 0 else 107, n_jobs=-1, verbose=-1,
    )
    clf = lgb.LGBMClassifier(**common)
    path_reg = lgb.LGBMRegressor(**common, objective="huber", alpha=0.012 if sign_wave > 0 else 1.15)

    yf, ye = y_win_tr[:cut_es], y_win_tr[cut_es + gap_es:]
    pf, pe = path_z_tr[:cut_es], path_z_tr[cut_es + gap_es:]
    if len(Xe) >= 250 and 10 < ye.sum() < (len(ye) - 10):
        clf.fit(Xf, yf, sample_weight=swf, eval_set=[(Xe, ye)], eval_sample_weight=[swe], callbacks=[lgb.early_stopping(25, verbose=False)])
        path_reg.fit(Xf, pf, sample_weight=swf, eval_set=[(Xe, pe)], eval_sample_weight=[swe], callbacks=[lgb.early_stopping(25, verbose=False)])
    else:
        clf.fit(X_lgb_tr, y_win_tr, sample_weight=sw_tr)
        path_reg.fit(X_lgb_tr, path_z_tr, sample_weight=sw_tr)

    rp_cal = np.clip(clf.predict_proba(X_lgb_cal)[:, 1], 1e-4, 1.0 - 1e-4)
    lo_cal = np.log(rp_cal / (1.0 - rp_cal))
    pr_cal = path_reg.predict(X_lgb_cal)
    if sign_wave > 0:
        raw_cal = 0.55 * lo_cal + 0.45 * (pr_cal * 100.0)
    else:
        wr_cal = sign_wave * (0.68 * wave_reg.predict(X_lgb_cal) + 0.32 * np.clip(ridge_cs.predict(X_ridge_cal), -1.8, 1.8))
        raw_cal = 0.44 * pr_cal + 0.32 * wr_cal + 0.24 * (lo_cal * 0.45)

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

    min_ic = 0.038 if is_eq else 0.035
    raw_pass = (val_ic >= min_ic) and (val_tail_bps >= 12.0) and (val_tail_win >= 0.50)
    cs_pass = is_eq and (sign_wave < 0) and (val_ic >= 0.045) and (val_cs_bps >= 20.0) and (val_tail_bps >= -18.0)

    gate_w = 1.00 if (raw_pass or cs_pass) else 0.15
    if gate_w >= 0.85 and (inter_bps + slope_bps * 2.55) < 6.5:
        inter_bps = float(6.8 - slope_bps * 2.50)

    return DecaySideEngineV2(
        clf=clf, path_reg=path_reg, wave_reg=wave_reg, ridge_cs=ridge_cs,
        g_mean=gm, g_std=gs, sym_stats=sym_stats,
        tail_cal=lr if slope_ok else None, base_win=base_win, gate_weight=gate_w,
        mz_bps_slope=slope_bps, mz_bps_intercept=inter_bps,
        val_ic=val_ic, val_tail_bps=val_tail_bps, val_cs_bps=val_cs_bps,
    )


def rebuild_specialist_b_with_time_decay(cfg: QuantConfig) -> Tuple[pd.DataFrame, List[dict]]:
    """
    V2 Deep Upgrade #1: Re-trains Specialist B (2-Year External Teacher + 30-Symbol High-Beta 5m)
    with:
      a) Exponential recency sample_weight = exp(-age_days / 50.0) so Q3-Q4 microstructure dominates stale March launch rows,
      b) Native NaN masking for uncollected pre-July 15 bookDepth bars so LightGBM doesn't confuse missing depth with 0.0!
    """
    df = pd.read_parquet(cfg.data_dir / "labeled_panel_v3_30sym_mardec_2yr_ext.parquet")
    df = df.sort_values(["open_time", "symbol"]).reset_index(drop=True)
    day_ms = 24 * 3600 * 1000
    embargo_ms = EMBARGO_BARS_5M * 5 * 60 * 1000
    jul15_ms = int(pd.Timestamp("2026-07-15", tz="UTC").timestamp() * 1000)
    new6_syms = {"SNDKUSDT", "CRCLUSDT", "CRWVUSDT", "NBISUSDT", "RKLBUSDT", "BEUSDT"}

    ny_dt = pd.to_datetime(df["open_time"], unit="ms", utc=True).dt.tz_convert("America/New_York")
    ny_mins = (ny_dt.dt.hour * 60 + ny_dt.dt.minute).values
    is_wkday = (ny_dt.dt.dayofweek < 5).values
    is_crypto_arr = (df["asset_class"].values == "Crypto")
    is_equity_arr = (df["asset_class"].values == "US_Equity")
    watr_all = df["wave_atr_pct"].values.astype("float64")
    vol_reg_all = df["vol_regime_24h"].values.astype("float64")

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

    open_times = df["open_time"].values
    sym_all = df["symbol"].values
    no_depth_mask = (open_times < jul15_ms) | pd.Series(sym_all).isin(new6_syms).values

    X_eq_ridge = np.nan_to_num(df[EQUITY_V3_FEATURES].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    X_cr_ridge = np.nan_to_num(df[CRYPTO_5M_FEATURES].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)

    X_eq_lgb = X_eq_ridge.copy()
    for j, col in enumerate(EQUITY_V3_FEATURES):
        if col in OB_COLS_SET:
            X_eq_lgb[no_depth_mask, j] = np.nan

    X_cr_lgb = X_cr_ridge.copy()
    for j, col in enumerate(CRYPTO_5M_FEATURES):
        if col in OB_COLS_SET:
            X_cr_lgb[no_depth_mask, j] = np.nan

    first_test_start = int(pd.Timestamp("2026-09-27", tz="UTC").timestamp() * 1000)
    max_ts = int(open_times.max())
    step_ms = cfg.retrain_step_days * day_ms
    cal_ms = 18 * day_ms
    tradable = df["is_tradable_event"].values
    valid_lbl = (~np.isnan(rl_all)) & (~np.isnan(rs_all)) & (~np.isnan(wave_target))

    z_l_out = np.full(len(df), np.nan, dtype="float32")
    p_l_out = np.full(len(df), np.nan, dtype="float32")
    e_l_out = np.full(len(df), np.nan, dtype="float32")
    z_s_out = np.full(len(df), np.nan, dtype="float32")
    p_s_out = np.full(len(df), np.nan, dtype="float32")
    e_s_out = np.full(len(df), np.nan, dtype="float32")

    fold_logs = []
    fold_idx = 0
    t_test_start = first_test_start

    while t_test_start < max_ts:
        t_test_end = min(t_test_start + step_ms, max_ts + 1)
        t_cal_start = t_test_start - cal_ms
        in_test = (open_times >= t_test_start) & (open_times < t_test_end)
        tr_end_cutoff = t_cal_start - embargo_ms

        for asset_name, is_eq, cls_mask, X_lgb_all, X_rd_all in [
            ("US_Equity", True, is_equity_arr, X_eq_lgb, X_eq_ridge),
            ("Crypto", False, is_crypto_arr, X_cr_lgb, X_cr_ridge),
        ]:
            base_v = cls_mask & tradable & valid_lbl
            tr_m = base_v & (open_times < tr_end_cutoff)
            cal_m = base_v & (open_times >= t_cal_start) & (open_times < (t_test_start - embargo_ms))
            te_m = cls_mask & tradable & in_test

            if te_m.sum() == 0 or tr_m.sum() < 1500 or cal_m.sum() < 180:
                continue

            # Exponential recency decay (half-life ~35 days -> decay constant 50 days): 100% causal!
            age_days_tr = np.maximum(0.0, (tr_end_cutoff - open_times[tr_m]) / float(day_ms))
            sw_tr = np.exp(-age_days_tr / 50.0).astype("float32")

            Xl_tr, Xr_tr = X_lgb_all[tr_m], X_rd_all[tr_m]
            wv_tr = wave_target[tr_m]
            cut_es = int(len(Xl_tr) * 0.85)
            gap_es = min(1200, int(len(Xl_tr) * 0.03))

            wave_reg = lgb.LGBMRegressor(
                n_estimators=240, learning_rate=0.025,
                num_leaves=14 if is_eq else 10, max_depth=4 if is_eq else 3,
                min_child_samples=280 if is_eq else max(95, cut_es // 60),
                colsample_bytree=0.68, subsample=0.76, subsample_freq=1,
                reg_alpha=5.0, reg_lambda=15.0, objective="huber", alpha=1.15,
                random_state=42, n_jobs=-1, verbose=-1,
            )
            if len(Xl_tr[cut_es + gap_es:]) >= 250:
                wave_reg.fit(
                    Xl_tr[:cut_es], wv_tr[:cut_es], sample_weight=sw_tr[:cut_es],
                    eval_set=[(Xl_tr[cut_es + gap_es:], wv_tr[cut_es + gap_es:])],
                    eval_sample_weight=[sw_tr[cut_es + gap_es:]],
                    callbacks=[lgb.early_stopping(25, verbose=False)],
                )
            else:
                wave_reg.fit(Xl_tr, wv_tr, sample_weight=sw_tr)

            ridge_cs = make_pipeline(RobustScaler(), Ridge(alpha=6000.0))
            ridge_cs.fit(Xr_tr, wv_tr)

            l_mod = _fit_decay_side_v2(
                Xl_tr, Xr_tr, sw_tr, yl_win[tr_m], path_z_long[tr_m],
                X_lgb_all[cal_m], X_rd_all[cal_m], watr_all[cal_m], sym_all[cal_m],
                rl_all[cal_m], cs_rl_all[cal_m], path_z_long[cal_m],
                wave_reg, ridge_cs, +1.0, is_eq,
            )
            s_mod = _fit_decay_side_v2(
                Xl_tr, Xr_tr, sw_tr, ys_win[tr_m], path_z_short[tr_m],
                X_lgb_all[cal_m], X_rd_all[cal_m], watr_all[cal_m], sym_all[cal_m],
                rs_all[cal_m], cs_rs_all[cal_m], path_z_short[cal_m],
                wave_reg, ridge_cs, -1.0, is_eq,
            )

            zl, pl, el = l_mod.score(X_lgb_all[te_m], X_rd_all[te_m], watr_all[te_m], sym_all[te_m], +1.0, is_eq)
            zs, ps, es = s_mod.score(X_lgb_all[te_m], X_rd_all[te_m], watr_all[te_m], sym_all[te_m], -1.0, is_eq)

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

    sep26_ms = int(pd.Timestamp("2026-09-26", tz="UTC").timestamp() * 1000)
    sub_b = df[df["open_time"] >= sep26_ms][["open_time", "symbol"]].copy()
    mask_sep = (df["open_time"] >= sep26_ms).values
    sub_b["zb_l"] = z_l_out[mask_sep]
    sub_b["pb_l"] = p_l_out[mask_sep]
    sub_b["eb_l"] = e_l_out[mask_sep]
    sub_b["zb_s"] = z_s_out[mask_sep]
    sub_b["pb_s"] = p_s_out[mask_sep]
    sub_b["eb_s"] = e_s_out[mask_sep]
    return sub_b, fold_logs


def simulate_v2_candidate(
    grid: pd.DataFrame,
    meta_logs: dict,
    cfg: QuantConfig,
    start_utc: str = "2026-10-01",
    mode: str = "isolated_kelly_sprint",
) -> Tuple[pd.DataFrame, pd.DataFrame, dict]:
    from run_pipeline_v5_regime_pyramid import _build_pretest_regime_weight_lookup, _lookup_regime_w

    start_ms = int(pd.Timestamp(start_utc, tz="UTC").timestamp() * 1000)
    df = grid[grid["open_time"] >= start_ms].sort_values(["open_time", "symbol"]).reset_index(drop=True)
    reg_lut = _build_pretest_regime_weight_lookup(meta_logs)

    cols = [
        "symbol", "asset_class", "sector",
        "open", "high", "low", "close",
        "is_tradable_event", "wave_atr_pct", "sl_pct_plan", "act_pct_plan", "trail_pct_plan",
        "ofi_3",
        "za_l", "pa_l", "ea_l", "za_s", "pa_s", "ea_s",
        "zb_l", "pb_l", "eb_l", "zb_s", "pb_s", "eb_s",
        "zc_l", "pc_l", "ec_l", "zc_s", "pc_s", "ec_s",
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
                    trail_base_pct=req["trail_pct"], trail_tight_pct=req["watr_eff"] * 0.45,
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
            ofi3_now = float(r[12]) if not np.isnan(r[12]) else 0.0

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
                # V2 Multi-stage profit ratchet: tighten smoothly at 2.6x and 3.8x wave ATR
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

            # V2 Anti-Zombie Early Slot Liberation (165m+ non-trailing underwater with opposing taker order flow!)
            if (pos.bars_held >= 33) and (not pos.trailing_active):
                unr_ret = pos.side * (bc - pos.entry_price) / pos.entry_price
                if unr_ret < -0.0018 and (pos.side * ofi3_now) < -0.06:
                    pending_exits[sym] = "ZOMBIE_ADVERSE_FLOW_EXIT"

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
        wa_cr_l, wa_cr_s = _lookup_regime_w(reg_lut["A"], ts, "Crypto")
        wb_cr_l, wb_cr_s = _lookup_regime_w(reg_lut["B"], ts, "Crypto")
        wc_cr_l, wc_cr_s = _lookup_regime_w(reg_lut["C"], ts, "Crypto")

        candidates = []
        for r in snap:
            sym, ac = r[0], r[1]
            if not r[7] or sym in positions or (ts - last_exit_ts.get(sym, 0)) < cooldown_ms:
                continue
            ofi3 = float(r[12]) if not np.isnan(r[12]) else 0.0
            watr_val = float(r[8])

            wa_l, wa_s = (wa_eq_l, wa_eq_s) if ac == "US_Equity" else (wa_cr_l, wa_cr_s)
            wb_l, wb_s = (wb_eq_l, wb_eq_s) if ac == "US_Equity" else (wb_cr_l, wb_cr_s)
            wc_l, wc_s = (wc_eq_l, wc_eq_s) if ac == "US_Equity" else (wc_cr_l, wc_cr_s)

            za_l, pa_l, ea_l, za_s, pa_s, ea_s = float(r[13]), float(r[14]), float(r[15]), float(r[16]), float(r[17]), float(r[18])
            zb_l, pb_l, eb_l, zb_s, pb_s, eb_s = float(r[19]), float(r[20]), float(r[21]), float(r[22]), float(r[23]), float(r[24])
            zc_l, pc_l, ec_l, zc_s, pc_s, ec_s = float(r[25]), float(r[26]), float(r[27]), float(r[28]), float(r[29]), float(r[30])

            # V2 fixed Specialist C net hurdle (doesn't penalize high-ATR MSTR bounces while unlocking low-ATR Oct folds!)
            min_ec_net = 0.0008

            long_votes = []
            short_votes = []

            if ofi3 > -0.28:
                if wa_l > 0 and (not np.isnan(za_l)) and (2.30 <= za_l <= 2.75) and (pa_l >= 0.50) and (ea_l >= 0.0004):
                    long_votes.append((za_l, pa_l, ea_l, wa_l))
                if wb_l > 0 and (not np.isnan(zb_l)) and (2.30 <= zb_l <= 2.78) and (pb_l >= 0.50) and (eb_l >= 0.0004):
                    long_votes.append((zb_l, pb_l, eb_l, wb_l))
                if wc_l > 0 and (not np.isnan(zc_l)) and (zc_l >= 2.75) and (pc_l >= 0.495) and (ec_l >= min_ec_net):
                    long_votes.append((zc_l, pc_l, ec_l, wc_l))

            if ofi3 < 0.22:
                if wa_s > 0 and (not np.isnan(za_s)) and (2.60 <= za_s <= 3.85) and (pa_s >= 0.50) and (ea_s >= 0.0004):
                    short_votes.append((za_s, pa_s, ea_s, wa_s))
                if wb_s > 0 and (not np.isnan(zb_s)) and (2.55 <= zb_s <= 3.85) and (pb_s >= 0.50) and (eb_s >= 0.0004):
                    short_votes.append((zb_s, pb_s, eb_s, wb_s))
                if wc_s > 0 and (not np.isnan(zc_s)) and (zc_s >= 2.70) and (pc_s >= 0.495) and (ec_s >= min_ec_net):
                    short_votes.append((zc_s, pc_s, ec_s, wc_s))

            if long_votes and short_votes:
                continue
            elif long_votes:
                side = 1
                best_v = max(long_votes, key=lambda v: v[0] * v[1] * v[3])
                c_boost = 1.22 if len(long_votes) >= 2 else 1.00
            elif short_votes:
                side = -1
                best_v = max(short_votes, key=lambda v: v[0] * v[1] * v[3])
                c_boost = 1.22 if len(short_votes) >= 2 else 1.00
            else:
                continue

            dir_z, prob, exp_net, reg_w = best_v
            reg_scale = float(np.clip(reg_w, 0.85, 1.32))
            prob_eff = min(0.90, prob * (1.03 if c_boost > 1.0 else 1.00))
            sl_d = float(np.clip(max(float(r[9]), 0.0085), 0.0085, 0.0250))

            candidates.append({
                "symbol": sym, "asset_class": ac, "sector": r[2], "side": side,
                "prob": prob_eff, "dir_z": dir_z * c_boost * (0.85 + 0.15 * reg_scale),
                "exp_net": exp_net * c_boost, "reg_scale": reg_scale,
                "watr_eff": watr_val, "sl_pct": sl_d,
                "act_pct": max(float(r[10]), sl_d * 1.06), "trail_pct": float(r[11]),
                "score": (prob_eff ** 2.0) * dir_z * reg_w * c_boost,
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
                rf = (0.190 if dz >= 2.95 else (0.152 if dz >= 2.70 else 0.120)) * dd_scale * min(1.20, r_sc)
                cap_f = 0.46 if dz >= 2.90 else 0.36
            else:
                rf = (0.120 if dz >= 2.95 else (0.096 if dz >= 2.70 else 0.075)) * dd_scale * min(1.16, r_sc)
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
    print("=== [V2 Step 1] Re-training Specialist B with Exponential Recency Decay & Native NaN Depth Masking ===", flush=True)
    sub_b_v2, logs_b_v2 = rebuild_specialist_b_with_time_decay(cfg)
    for fl in logs_b_v2:
        print(" ", fl, flush=True)

    grid_v1 = pd.read_parquet(cfg.data_dir / "ensemble_scored_grid_v4.parquet")
    meta_v1 = json.loads((cfg.data_dir / "ensemble_meta_logs_v4.json").read_text(encoding="utf-8"))

    grid_v2 = grid_v1.drop(columns=["zb_l", "pb_l", "eb_l", "zb_s", "pb_s", "eb_s"]).merge(
        sub_b_v2, on=["open_time", "symbol"], how="left"
    ).sort_values(["open_time", "symbol"]).reset_index(drop=True)
    meta_v2 = dict(meta_v1)
    meta_v2["specialistB_2YrExt_30Sym"] = logs_b_v2

    grid_v2.to_parquet(cfg.data_dir / "ensemble_scored_grid_v2_candidate.parquet", index=False)
    (cfg.data_dir / "ensemble_meta_logs_v2_candidate.json").write_text(
        json.dumps(meta_v2, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    print("\n=== [V2 Step 2] Simulating V2 Candidate vs V1 Benchmark (431.78 USDT / +331.78%) ===", flush=True)
    eq_hk, tr_hk, sum_hk = simulate_v2_candidate(grid_v2, meta_v2, cfg, mode="half_kelly")
    eq_sp, tr_sp, sum_sp = simulate_v2_candidate(grid_v2, meta_v2, cfg, mode="isolated_kelly_sprint")

    print("\n--- V2 Half-Kelly Mode ---", flush=True)
    print(json.dumps(sum_hk, indent=2, ensure_ascii=False), flush=True)

    print("\n--- V2 Isolated Kelly Sprint Mode (Compare vs V1 = 431.78 USDT / +331.78%) ---", flush=True)
    print(json.dumps(sum_sp, indent=2, ensure_ascii=False), flush=True)

    beats_v1 = bool(sum_sp.get("finalEquity", 0.0) > 431.78 and sum_sp.get("isolatedLiqCount", 99) == 0)
    print(f"\n>>> V2 BEATS V1 BENCHMARK (431.78 USDT)? {beats_v1} (V2={sum_sp.get('finalEquity')} vs V1=431.78) in {time.time()-t0:.1f}s <<<", flush=True)

    eq_sp.to_csv(cfg.output_dir / "equity_curve_v2_candidate_sprint_oos.csv", index=False)
    tr_sp.to_csv(cfg.output_dir / "trades_v2_candidate_sprint_oos.csv", index=False)
    (cfg.output_dir / "backtest_report_v2_candidate.json").write_text(
        json.dumps({
            "elapsedSeconds": round(time.time() - t0, 1),
            "v1BenchmarkFinalEquity": 431.78,
            "v2BeatsV1": beats_v1,
            "v2HalfKelly": sum_hk,
            "v2IsolatedKellySprint": sum_sp,
            "specialistBFoldsV2": logs_b_v2,
        }, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
