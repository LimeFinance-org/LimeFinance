import warnings
from dataclasses import dataclass
from typing import List, Optional, Tuple
import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression, Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import RobustScaler

from .config import QuantConfig

warnings.filterwarnings("ignore", category=UserWarning)

EQUITY_ALPHA_FEATURES: List[str] = [
    "vol_regime_24h", "vol_compression_4h",
    "ret_1_atr", "ret_2_atr", "ret_4_atr", "ret_8_atr", "ret_16_atr",
    "vwap_stretch_4h", "vwap_stretch_12h", "bb_zscore_20",
    "range_pos_4h", "range_pos_12h", "rsi_fast_8",
    "upper_wick_atr", "lower_wick_atr", "body_atr", "reversal_hammer_score",
    "ofi_1", "ofi_2", "ofi_4", "ofi_8", "ofi_accel",
    "flow_price_div_4", "flow_price_div_2",
    "rvol_4h", "tod_rvol_10d", "avg_trade_size_rel",
    "prem_bps", "prem_zscore_8h", "prem_change_30m_bps", "prem_stretch_interaction",
    "sin_ny_time", "cos_ny_time", "is_us_open_hour", "is_us_regular", "is_us_premarket",
    "qqq_ret_1_atr", "qqq_ret_4_atr", "qqq_ofi_2", "spy_ret_1_atr",
    "btc_ret_1_atr", "btc_ret_4_atr", "btc_ofi_2",
    "sector_peer_ret_1", "sector_peer_ret_4", "sector_peer_ofi_2",
    "rel_to_sector_1_atr", "rel_to_sector_4_atr", "rel_to_bench_4_atr",
    "cs_rank_ret_4", "cs_rank_vwap_stretch", "cs_rank_ofi_2", "cs_rank_prem_z",
    "sector_id",
]

CRYPTO_ALPHA_FEATURES: List[str] = [
    "vol_regime_24h", "vol_compression_4h",
    "ret_1_atr", "ret_2_atr", "ret_4_atr", "ret_8_atr", "ret_16_atr",
    "vwap_stretch_4h", "vwap_stretch_12h", "bb_zscore_20",
    "range_pos_4h", "range_pos_12h", "rsi_fast_8",
    "upper_wick_atr", "lower_wick_atr", "body_atr", "reversal_hammer_score",
    "ofi_1", "ofi_2", "ofi_4", "ofi_8", "ofi_accel",
    "flow_price_div_4", "flow_price_div_2",
    "rvol_4h", "tod_rvol_10d", "avg_trade_size_rel",
    "prem_bps", "prem_zscore_8h", "prem_change_30m_bps", "prem_stretch_interaction",
    "btc_ret_1_atr", "btc_ret_4_atr", "btc_ofi_2",
    "sector_peer_ret_1", "sector_peer_ret_4", "sector_peer_ofi_2",
    "rel_to_sector_1_atr", "rel_to_sector_4_atr", "rel_to_bench_4_atr",
    "cs_rank_ret_4", "cs_rank_vwap_stretch", "cs_rank_ofi_2", "cs_rank_prem_z",
]


@dataclass
class AssetClassWaveEngine:
    cs_lgb: lgb.LGBMRegressor
    raw_lgb: lgb.LGBMRegressor
    ridge_cs: object
    cs_weight: float
    mz_scale: float
    z_std_cal: float
    cal_long: Optional[LogisticRegression]
    cal_short: Optional[LogisticRegression]
    base_win_long: float
    base_win_short: float
    gate_long: float
    gate_short: float
    val_ic: float

    def predict_wave_and_probs(self, X: np.ndarray, atr_arr: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        z_cs = 0.60 * self.cs_lgb.predict(X) + 0.40 * np.clip(self.ridge_cs.predict(X), -1.8, 1.8)
        z_raw = self.raw_lgb.predict(X)
        raw_blend = self.cs_weight * z_cs + (1.0 - self.cs_weight) * z_raw
        z_sigma = raw_blend / max(self.z_std_cal, 1e-6)
        exp_gross = (raw_blend * self.mz_scale) * atr_arr

        z_l = np.clip(z_sigma, -4.0, 4.0).reshape(-1, 1)
        z_s = np.clip(-z_sigma, -4.0, 4.0).reshape(-1, 1)

        if self.cal_long is not None:
            p_l = self.cal_long.predict_proba(z_l)[:, 1]
            p_l = self.base_win_long + self.gate_long * (p_l - self.base_win_long)
        else:
            p_l = np.full(len(X), self.base_win_long * self.gate_long)

        if self.cal_short is not None:
            p_s = self.cal_short.predict_proba(z_s)[:, 1]
            p_s = self.base_win_short + self.gate_short * (p_s - self.base_win_short)
        else:
            p_s = np.full(len(X), self.base_win_short * self.gate_short)

        return (
            exp_gross.astype("float32"),
            z_sigma.astype("float32"),
            np.clip(p_l, 0.05, 0.90).astype("float32"),
            np.clip(p_s, 0.05, 0.90).astype("float32"),
        )


def _fit_asset_wave_engine(
    X_tr: np.ndarray,
    cs_z_tr: np.ndarray,
    raw_z_tr: np.ndarray,
    X_cal: np.ndarray,
    atr_cal: np.ndarray,
    raw_z_cal: np.ndarray,
    y_l_cal: np.ndarray,
    r_l_cal: np.ndarray,
    y_s_cal: np.ndarray,
    r_s_cal: np.ndarray,
    is_equity: bool,
    cfg: QuantConfig,
) -> Optional[AssetClassWaveEngine]:
    if len(X_tr) < 500:
        return None

    # Chronological internal split of X_tr (first 85% fit, last 15% with purge gap for early stopping!)
    # Keeps X_cal 100% untouched for out-of-fold probability calibration & regime gating!
    n_tr = len(X_tr)
    cut_es = int(n_tr * 0.84)
    gap_es = min(400, int(n_tr * 0.03))
    X_fit, X_es = X_tr[:cut_es], X_tr[cut_es + gap_es:]
    cs_fit, cs_es = cs_z_tr[:cut_es], cs_z_tr[cut_es + gap_es:]
    rw_fit, rw_es = raw_z_tr[:cut_es], raw_z_tr[cut_es + gap_es:]

    min_leaf = 160 if is_equity else max(60, len(X_fit) // 50)
    params = dict(
        n_estimators=240,
        learning_rate=0.025,
        num_leaves=10,
        max_depth=3,
        min_child_samples=min_leaf,
        colsample_bytree=0.68,
        subsample=0.78,
        subsample_freq=1,
        reg_alpha=5.0,
        reg_lambda=15.0,
        objective="huber",
        alpha=1.1,
        random_state=42,
        n_jobs=-1,
        verbose=-1,
    )
    cs_lgb = lgb.LGBMRegressor(**params)
    raw_lgb = lgb.LGBMRegressor(**params)

    if len(X_es) >= 100:
        cs_lgb.fit(X_fit, cs_fit, eval_set=[(X_es, cs_es)], callbacks=[lgb.early_stopping(25, verbose=False)])
        raw_lgb.fit(X_fit, rw_fit, eval_set=[(X_es, rw_es)], callbacks=[lgb.early_stopping(25, verbose=False)])
    else:
        cs_lgb.fit(X_tr, cs_z_tr)
        raw_lgb.fit(X_tr, raw_z_tr)

    ridge_cs = make_pipeline(RobustScaler(), Ridge(alpha=4000.0))
    ridge_cs.fit(X_tr, cs_z_tr)

    # Pure Cross-Sectional Excess Sharpe for US Equities (eliminates macro Nasdaq drift flip-flops!)
    # Blended Cross-Sectional + Mean-Reversion Sharpe for 3-coin Crypto basket
    cs_w = 0.90 if is_equity else 0.55

    if len(X_cal) < 80:
        return AssetClassWaveEngine(
            cs_lgb=cs_lgb, raw_lgb=raw_lgb, ridge_cs=ridge_cs, cs_weight=cs_w,
            mz_scale=1.0, z_std_cal=0.25,
            cal_long=None, cal_short=None, base_win_long=0.50, base_win_short=0.50,
            gate_long=0.5, gate_short=0.5, val_ic=0.02,
        )

    z_cs_cal = 0.60 * cs_lgb.predict(X_cal) + 0.40 * np.clip(ridge_cs.predict(X_cal), -1.8, 1.8)
    z_cal_unscaled = cs_w * z_cs_cal + (1.0 - cs_w) * raw_lgb.predict(X_cal)
    z_std = float(max(np.std(z_cal_unscaled), 1e-5))
    z_sigma_cal = z_cal_unscaled / z_std

    val_ic = float(pd.Series(z_cal_unscaled).corr(pd.Series(raw_z_cal), method="spearman"))
    if np.isnan(val_ic):
        val_ic = 0.0

    # True OLS Mincer-Zarnowitz forecast scale fitted strictly on pre-test calibration window
    if val_ic > 0.008:
        cov_zy = float(np.mean((z_cal_unscaled - z_cal_unscaled.mean()) * (raw_z_cal - raw_z_cal.mean())))
        mz_scale = float(np.clip(cov_zy / (z_std ** 2 + 1e-6), 0.80, 3.20))
    else:
        mz_scale = 0.30

    eg_cal = (z_cal_unscaled * mz_scale) * atr_cal

    def _calibrate_side(dir_sigma: np.ndarray, dir_eg: np.ndarray, y_c: np.ndarray, r_c: np.ndarray):
        base_w = float(np.mean(y_c))
        lr = LogisticRegression(C=0.6)
        # Calibrate strictly on bars with sufficient volatility move (>= 18 bps expected gross)
        active_band = (dir_eg >= 0.0014) | (dir_sigma <= 0.5)
        if active_band.sum() >= 60 and 5 < y_c[active_band].sum() < (active_band.sum() - 5):
            lr.fit(np.clip(dir_sigma[active_band], -4.0, 4.0).reshape(-1, 1), y_c[active_band].astype(int))
            slope_ok = lr.coef_[0][0] > 0.005
        else:
            slope_ok = False

        # Evaluate empirical validation net return on the actual tradable hurdle (dir_eg >= entry_gross_hurdle * 0.9)
        cand = (dir_sigma >= cfg.entry_z_hurdle * 0.90) & (dir_eg >= cfg.entry_gross_hurdle * 0.90)
        emp_net_bps = float(np.mean(r_c[cand]) * 1e4) if cand.sum() >= 6 else (0.0 if val_ic > 0.02 else -10.0)

        if val_ic < -0.005 or emp_net_bps < -22.0:
            return (lr if slope_ok else None), base_w, 0.15
        elif emp_net_bps < -8.0:
            return (lr if slope_ok else None), base_w, 0.80
        else:
            return (lr if slope_ok else None), base_w, 1.00

    cal_l, bw_l, g_l = _calibrate_side(z_sigma_cal, eg_cal, y_l_cal, r_l_cal)
    cal_s, bw_s, g_s = _calibrate_side(-z_sigma_cal, -eg_cal, y_s_cal, r_s_cal)

    return AssetClassWaveEngine(
        cs_lgb=cs_lgb, raw_lgb=raw_lgb, ridge_cs=ridge_cs, cs_weight=cs_w,
        mz_scale=mz_scale, z_std_cal=z_std,
        cal_long=cal_l, cal_short=cal_s,
        base_win_long=bw_l, base_win_short=bw_s,
        gate_long=g_l, gate_short=g_s,
        val_ic=val_ic,
    )


def run_purged_walk_forward(panel: pd.DataFrame, cfg: QuantConfig) -> Tuple[pd.DataFrame, List[dict]]:
    df = panel.sort_values(["open_time", "symbol"]).reset_index(drop=True).copy()
    day_ms = 24 * 3600 * 1000
    embargo_ms = cfg.embargo_bars * 15 * 60 * 1000

    min_ts = int(df["open_time"].min())
    max_ts = int(df["open_time"].max())

    first_test_start = min_ts + (cfg.min_train_days + cfg.calibration_days) * day_ms
    step_ms = cfg.retrain_step_days * day_ms
    cal_ms = cfg.calibration_days * day_ms

    X_eq_all = np.nan_to_num(df[EQUITY_ALPHA_FEATURES].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    X_cr_all = np.nan_to_num(df[CRYPTO_ALPHA_FEATURES].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    atr_all = df["atr_pct"].values.astype("float64")
    open_times = df["open_time"].values
    tradable = df["is_tradable_event"].values
    is_crypto_arr = (df["asset_class"].values == "Crypto")
    is_equity_arr = (df["asset_class"].values == "US_Equity")

    cs_z_all = df["cs_excess_z"].values
    raw_z_all = df["raw_wave_z"].values
    y_long_all = df["y_long"].values
    r_long_all = df["net_ret_long"].values
    y_short_all = df["y_short"].values
    r_short_all = df["net_ret_short"].values

    exp_gross_out = np.full(len(df), np.nan, dtype="float32")
    z_sigma_out = np.full(len(df), np.nan, dtype="float32")
    prob_l_out = np.full(len(df), np.nan, dtype="float32")
    prob_s_out = np.full(len(df), np.nan, dtype="float32")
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
            base_valid = cls_mask & tradable & (~np.isnan(raw_z_all)) & (~np.isnan(y_long_all))
            tr_mask = base_valid & (open_times < (t_cal_start - embargo_ms))
            cal_mask = base_valid & (open_times >= t_cal_start) & (open_times < (t_test_start - embargo_ms))
            te_mask = cls_mask & tradable & in_test_time

            if te_mask.sum() == 0 or tr_mask.sum() < 500:
                continue

            engine = _fit_asset_wave_engine(
                X_mat[tr_mask], cs_z_all[tr_mask], raw_z_all[tr_mask],
                X_mat[cal_mask], atr_all[cal_mask], cs_z_all[cal_mask] if is_eq else raw_z_all[cal_mask],
                y_long_all[cal_mask], r_long_all[cal_mask],
                y_short_all[cal_mask], r_short_all[cal_mask],
                is_equity=is_eq, cfg=cfg,
            )
            if engine is None:
                continue

            eg_te, zs_te, pl_te, ps_te = engine.predict_wave_and_probs(X_mat[te_mask], atr_all[te_mask])
            exp_gross_out[te_mask] = eg_te
            z_sigma_out[te_mask] = zs_te
            prob_l_out[te_mask] = pl_te
            prob_s_out[te_mask] = ps_te

            te_eval = te_mask & (~np.isnan(cs_z_all))
            oos_ic = np.nan
            if te_eval.sum() > 30:
                ref_te = cs_z_all[te_eval] if is_eq else raw_z_all[te_eval]
                oos_ic = float(pd.Series(z_sigma_out[te_eval]).corr(pd.Series(ref_te), method="spearman"))

            fold_logs.append({
                "fold": fold_idx,
                "assetClass": asset_name,
                "testStart": pd.to_datetime(t_test_start, unit="ms", utc=True).strftime("%Y-%m-%d"),
                "testEnd": pd.to_datetime(t_test_end - 1, unit="ms", utc=True).strftime("%Y-%m-%d"),
                "trainSamples": int(tr_mask.sum()),
                "calSamples": int(cal_mask.sum()),
                "testSamples": int(te_mask.sum()),
                "valIC": round(engine.val_ic, 4),
                "oosIC": round(oos_ic, 4) if not np.isnan(oos_ic) else None,
                "gateLong": engine.gate_long,
                "gateShort": engine.gate_short,
            })

        fold_idx += 1
        t_test_start += step_ms

    df["exp_gross_move"] = exp_gross_out
    df["z_sigma"] = z_sigma_out
    df["prob_long"] = prob_l_out
    df["prob_short"] = prob_s_out
    df["wf_fold"] = wf_fold_out
    return df, fold_logs
