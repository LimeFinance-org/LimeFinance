import json
import time
import warnings
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import RobustScaler

from lime_quant.backtester import summarize_performance
from lime_quant.backtester_5m import IsolatedPosition5m, _compute_best_3d_burst_pct
from lime_quant.config import QuantConfig
from lime_quant.features_5m import EQUITY_5M_FEATURES
from lime_quant.labeling_5m import MAX_HOLD_BARS_5M
from lime_quant.trainer_5m import _fit_one_side_5m
from run_pipeline_v3_turbo import EMBARGO_BARS_5M, EQUITY_V3_FEATURES, _fit_side_v3
from run_pipeline_v5_regime_pyramid import _build_pretest_regime_weight_lookup, _lookup_regime_w
from run_v5_pit_dynamic_216_market import SYNTHETIC_OR_NON_US_STOCK
from train_and_verify_v2 import OB_COLS_SET, _fit_decay_side_v2
from train_and_verify_v4_trend_and_antifit import EQUITY_TREND_G_FEATURES
from train_and_verify_v5_dual_family_trend_reversal import DualFamilyTrendSideModelV5, _fit_dual_family_trend_side_v5
from verify_universal_216_pit_rule import load_true_60sym_grid_with_real_bookdepth

warnings.filterwarnings("ignore", category=UserWarning)

ROOT_DIR = Path(r"c:\Users\baby\Desktop\LimeFinance")
PIT_DIR = ROOT_DIR / "data" / "pit_market_v6"
SCRATCH = Path(r"C:\Users\baby\.gemini\antigravity\brain\15a4c872-8d95-4a08-9637-c88fafc43d25\scratch")


def score_new30_on_specialists_abd(cfg: QuantConfig) -> pd.DataFrame:
    """
    Zero-Leakage Walk-Forward Scoring of the 30 Dynamic PIT US Equities on Core Specialists A, B, and D:
      - Specialist A: trained strictly on core 24-symbol `labeled_panel_5m_oi_depth_v2.parquet` (`< t_cal_start - 6.5h`),
                      calibrated on `cal_m`, scored OOS on the 30 dynamic PIT equities.
      - Specialist B: trained strictly on core `labeled_panel_v3_30sym_mardec_2yr_ext.parquet` (`< t_cal_start - 6.5h`),
                      calibrated on `cal_m`, scored OOS on the 30 dynamic PIT equities.
      - Specialist D: trained strictly on core `labeled_panel_v3_30sym_mardec_2yr_ext.parquet` with causal exponential
                      recency decay `exp(-age_days / 50.0)` + pre-Jul15 NaN depth routing, scored OOS on the 30 dynamic PIT equities.
    """
    out_cache = PIT_DIR / "scored_new30_specialists_abd_v7.parquet"
    if out_cache.exists():
        print("  [V7 Spec A/B/D on New30] Loaded cached OOS scores.", flush=True)
        return pd.read_parquet(out_cache)

    t0 = time.time()
    day_ms = 24 * 3600 * 1000
    embargo_ms = EMBARGO_BARS_5M * 5 * 60 * 1000
    jul15_ms = int(pd.Timestamp("2026-07-15", tz="UTC").timestamp() * 1000)
    sep27_ms = int(pd.Timestamp("2026-09-27", tz="UTC").timestamp() * 1000)

    new_df = pd.read_parquet(PIT_DIR / "new30_labeled_hybrid_v5_panel.parquet")
    new_oos = new_df[new_df["open_time"] >= sep27_ms].sort_values(["open_time", "symbol"]).reset_index(drop=True).copy()
    # Map V3 hybrid teacher column names to V2/B/D expected names
    new_oos["ext_teacher_cs_z"] = new_oos["ext_teacher_v3_cs_z"].astype("float32")
    new_oos["ext_vwap_z18_aligned"] = new_oos["ext_vwap_z18_v3"].astype("float32")
    new_oos["ext_rel_sec_r4_aligned"] = new_oos["ext_rel_sec_r4_v3"].astype("float32")

    ny_new = pd.to_datetime(new_oos["open_time"], unit="ms", utc=True).dt.tz_convert("America/New_York")
    nym_new = (ny_new.dt.hour * 60 + ny_new.dt.minute).values
    wk_new = (ny_new.dt.dayofweek < 5).values
    watr_new = new_oos["wave_atr_pct"].values.astype("float64")
    vreg_new = new_oos["vol_regime_24h"].values.astype("float64")
    trad_new_a = wk_new & (nym_new >= 420) & (nym_new < 940) & (watr_new >= 0.0028) & (vreg_new <= cfg.max_vol_regime_shock)
    trad_new_bd = wk_new & (nym_new >= 420) & (nym_new < 940) & (watr_new >= 0.0028) & (vreg_new <= 2.65)

    ot_new = new_oos["open_time"].values
    sym_new = new_oos["symbol"].values
    X_new_a = np.nan_to_num(new_oos[EQUITY_5M_FEATURES].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    X_new_bd_rd = np.nan_to_num(new_oos[EQUITY_V3_FEATURES].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    X_new_bd_lgb = X_new_bd_rd.copy()

    cols_abd = [
        "za_l", "pa_l", "ea_l", "za_s", "pa_s", "ea_s",
        "zb_l", "pb_l", "eb_l", "zb_s", "pb_s", "eb_s",
        "zd_l", "pd_l", "ed_l", "zd_s", "pd_s", "ed_s",
    ]
    buf = {c: np.full(len(new_oos), np.nan, dtype="float32") for c in cols_abd}

    # --- 1) Specialist A (on labeled_panel_5m_oi_depth_v2.parquet) ---
    print("  [V7 Spec-A] Scoring 30 dynamic PIT equities via core Specialist A...", flush=True)
    pa = pd.read_parquet(cfg.data_dir / "labeled_panel_5m_oi_depth_v2.parquet").sort_values(["open_time", "symbol"]).reset_index(drop=True)
    ny_a = pd.to_datetime(pa["open_time"], unit="ms", utc=True).dt.tz_convert("America/New_York")
    nym_a = (ny_a.dt.hour * 60 + ny_a.dt.minute).values
    wk_a = (ny_a.dt.dayofweek < 5).values
    is_eq_a = (pa["asset_class"].values == "US_Equity")
    watr_a = pa["wave_atr_pct"].values.astype("float64")
    vreg_a = pa["vol_regime_24h"].values.astype("float64")
    trad_a = is_eq_a & wk_a & (nym_a >= 420) & (nym_a < 940) & (watr_a >= 0.0028) & (vreg_a <= cfg.max_vol_regime_shock)

    med_rs_a = pa.groupby(["open_time", "asset_class"], observed=True)["net_ret_short"].transform("median").values
    rl_a, rs_a = pa["net_ret_long"].values, pa["net_ret_short"].values
    pz_l_a = np.clip(rl_a, -0.04, 0.08).astype("float32")
    pz_s_a = np.clip((0.72 * (rs_a - med_rs_a) + 0.28 * rs_a) / np.clip(watr_a, 0.0030, 0.0300), -4.5, 4.5).astype("float32")
    yl_a, ys_a = (rl_a > 0.0010).astype("float32"), (rs_a > 0.0006).astype("float32")
    wv_a = pa["cs_excess_z"].values.astype("float32")
    valid_a = (~np.isnan(rl_a)) & (~np.isnan(rs_a)) & (~np.isnan(wv_a))
    X_a = np.nan_to_num(pa[EQUITY_5M_FEATURES].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    ot_a, sym_a = pa["open_time"].values, pa["symbol"].values

    t_start_a = int(ot_a.min()) + (56 + 18) * day_ms
    max_ts_a = int(ot_a.max())
    step_ms = cfg.retrain_step_days * day_ms
    cal_ms = 18 * day_ms

    cur_t = t_start_a
    while cur_t < max_ts_a:
        end_t = min(cur_t + step_ms, max_ts_a + 1)
        cal_t = cur_t - cal_ms
        te_new_m = trad_new_a & (ot_new >= cur_t) & (ot_new < end_t)
        if te_new_m.sum() > 0:
            bv = trad_a & valid_a
            tr_m = bv & (ot_a < (cal_t - embargo_ms))
            cal_m = bv & (ot_a >= cal_t) & (ot_a < (cur_t - embargo_ms))
            if tr_m.sum() >= 1000 and cal_m.sum() >= 180:
                X_tr_m, wv_tr = X_a[tr_m], wv_a[tr_m]
                cut_es, gap_es = int(len(X_tr_m) * 0.84), min(900, int(len(X_tr_m) * 0.03))
                w_reg = lgb.LGBMRegressor(
                    n_estimators=240, learning_rate=0.025, num_leaves=12, max_depth=4,
                    min_child_samples=260, colsample_bytree=0.68, subsample=0.76, subsample_freq=1,
                    reg_alpha=5.0, reg_lambda=15.0, objective="huber", alpha=1.15,
                    random_state=42, n_jobs=-1, verbose=-1,
                )
                if len(X_tr_m[cut_es + gap_es:]) >= 200:
                    w_reg.fit(X_tr_m[:cut_es], wv_tr[:cut_es], eval_set=[(X_tr_m[cut_es + gap_es:], wv_tr[cut_es + gap_es:])], callbacks=[lgb.early_stopping(25, verbose=False)])
                else:
                    w_reg.fit(X_tr_m, wv_tr)
                r_cs = make_pipeline(RobustScaler(), Ridge(alpha=5500.0))
                r_cs.fit(X_tr_m, wv_tr)

                lm = _fit_one_side_5m(X_tr_m, yl_a[tr_m], pz_l_a[tr_m], wv_tr, X_a[cal_m], watr_a[cal_m], sym_a[cal_m], rl_a[cal_m], pz_l_a[cal_m], w_reg, r_cs, +1.0, True)
                sm = _fit_one_side_5m(X_tr_m, ys_a[tr_m], pz_s_a[tr_m], wv_tr, X_a[cal_m], watr_a[cal_m], sym_a[cal_m], rs_a[cal_m], pz_s_a[cal_m], w_reg, r_cs, -1.0, True)
                zl, pl, el = lm.score_side(X_new_a[te_new_m], watr_new[te_new_m], sym_new[te_new_m], +1.0, True)
                zs, ps, es = sm.score_side(X_new_a[te_new_m], watr_new[te_new_m], sym_new[te_new_m], -1.0, True)
                buf["za_l"][te_new_m], buf["pa_l"][te_new_m], buf["ea_l"][te_new_m] = zl, pl, el
                buf["za_s"][te_new_m], buf["pa_s"][te_new_m], buf["ea_s"][te_new_m] = zs, ps, es
        cur_t += step_ms
    del pa, X_a

    # --- 2) Specialists B & D (on labeled_panel_v3_30sym_mardec_2yr_ext.parquet) ---
    print("  [V7 Spec-B & Spec-D] Scoring 30 dynamic PIT equities via core Specialists B & D...", flush=True)
    pbd = pd.read_parquet(cfg.data_dir / "labeled_panel_v3_30sym_mardec_2yr_ext.parquet").sort_values(["open_time", "symbol"]).reset_index(drop=True)
    ny_b = pd.to_datetime(pbd["open_time"], unit="ms", utc=True).dt.tz_convert("America/New_York")
    nym_b = (ny_b.dt.hour * 60 + ny_b.dt.minute).values
    wk_b = (ny_b.dt.dayofweek < 5).values
    is_eq_b = (pbd["asset_class"].values == "US_Equity")
    watr_b = pbd["wave_atr_pct"].values.astype("float64")
    vreg_b = pbd["vol_regime_24h"].values.astype("float64")
    trad_b = is_eq_b & wk_b & (nym_b >= 420) & (nym_b < 940) & (watr_b >= 0.0028) & (vreg_b <= 2.65)

    med_rl_b = pbd.groupby(["open_time", "asset_class"], observed=True)["net_ret_long"].transform("median").values
    med_rs_b = pbd.groupby(["open_time", "asset_class"], observed=True)["net_ret_short"].transform("median").values
    rl_b, rs_b = pbd["net_ret_long"].values, pbd["net_ret_short"].values
    cs_rl_b, cs_rs_b = rl_b - med_rl_b, rs_b - med_rs_b
    pz_l_b = np.clip(rl_b, -0.045, 0.09).astype("float32")
    pz_s_b = np.clip((0.72 * cs_rs_b + 0.28 * rs_b) / np.clip(watr_b, 0.0030, 0.0350), -4.5, 4.5).astype("float32")
    yl_b, ys_b = (rl_b > 0.0010).astype("float32"), (rs_b > 0.0006).astype("float32")
    wv_b = pbd["cs_excess_z"].values.astype("float32")
    valid_b = (~np.isnan(rl_b)) & (~np.isnan(rs_b)) & (~np.isnan(wv_b))
    ot_b, sym_b = pbd["open_time"].values, pbd["symbol"].values

    X_b_rd = np.nan_to_num(pbd[EQUITY_V3_FEATURES].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    X_d_lgb = X_b_rd.copy()
    new6_syms = {"SNDKUSDT", "CRCLUSDT", "CRWVUSDT", "NBISUSDT", "RKLBUSDT", "BEUSDT"}
    no_dep_d = (ot_b < jul15_ms) | pd.Series(sym_b).isin(new6_syms).values
    for j, col in enumerate(EQUITY_V3_FEATURES):
        if col in OB_COLS_SET:
            X_d_lgb[no_dep_d, j] = np.nan

    cur_t = sep27_ms
    max_ts_b = int(ot_b.max())
    while cur_t < max_ts_b:
        end_t = min(cur_t + step_ms, max_ts_b + 1)
        cal_t = cur_t - cal_ms
        tr_cut = cal_t - embargo_ms
        te_new_m = trad_new_bd & (ot_new >= cur_t) & (ot_new < end_t)
        if te_new_m.sum() > 0:
            bv = trad_b & valid_b
            tr_m = bv & (ot_b < tr_cut)
            cal_m = bv & (ot_b >= cal_t) & (ot_b < (cur_t - embargo_ms))
            if tr_m.sum() >= 1500 and cal_m.sum() >= 180:
                # Specialist B
                Xb_tr, wv_tr = X_b_rd[tr_m], wv_b[tr_m]
                cut_es, gap_es = int(len(Xb_tr) * 0.85), min(1200, int(len(Xb_tr) * 0.03))
                w_reg_b = lgb.LGBMRegressor(
                    n_estimators=240, learning_rate=0.025, num_leaves=14, max_depth=4,
                    min_child_samples=320, colsample_bytree=0.68, subsample=0.76, subsample_freq=1,
                    reg_alpha=5.5, reg_lambda=16.0, objective="huber", alpha=1.15,
                    random_state=42, n_jobs=-1, verbose=-1,
                )
                w_reg_b.fit(Xb_tr[:cut_es], wv_tr[:cut_es], eval_set=[(Xb_tr[cut_es + gap_es:], wv_tr[cut_es + gap_es:])], callbacks=[lgb.early_stopping(25, verbose=False)])
                r_cs_b = make_pipeline(RobustScaler(), Ridge(alpha=6000.0))
                r_cs_b.fit(Xb_tr, wv_tr)
                lb = _fit_side_v3(Xb_tr, yl_b[tr_m], pz_l_b[tr_m], X_b_rd[cal_m], watr_b[cal_m], sym_b[cal_m], rl_b[cal_m], cs_rl_b[cal_m], pz_l_b[cal_m], w_reg_b, r_cs_b, +1.0, True)
                sb = _fit_side_v3(Xb_tr, ys_b[tr_m], pz_s_b[tr_m], X_b_rd[cal_m], watr_b[cal_m], sym_b[cal_m], rs_b[cal_m], cs_rs_b[cal_m], pz_s_b[cal_m], w_reg_b, r_cs_b, -1.0, True)
                zl, pl, el = lb.score(X_new_bd_rd[te_new_m], watr_new[te_new_m], sym_new[te_new_m], +1.0, True)
                zs, ps, es = sb.score(X_new_bd_rd[te_new_m], watr_new[te_new_m], sym_new[te_new_m], -1.0, True)
                buf["zb_l"][te_new_m], buf["pb_l"][te_new_m], buf["eb_l"][te_new_m] = zl, pl, el
                buf["zb_s"][te_new_m], buf["pb_s"][te_new_m], buf["eb_s"][te_new_m] = zs, ps, es

                # Specialist D (Recency-Weighted tau=50d + NaN Depth Routing)
                sw_d = np.exp(-np.maximum(0.0, (tr_cut - ot_b[tr_m]) / float(day_ms)) / 50.0).astype("float32")
                Xd_tr = X_d_lgb[tr_m]
                w_reg_d = lgb.LGBMRegressor(
                    n_estimators=240, learning_rate=0.025, num_leaves=14, max_depth=4,
                    min_child_samples=280, colsample_bytree=0.68, subsample=0.76, subsample_freq=1,
                    reg_alpha=5.0, reg_lambda=15.0, objective="huber", alpha=1.15,
                    random_state=42, n_jobs=-1, verbose=-1,
                )
                w_reg_d.fit(
                    Xd_tr[:cut_es], wv_tr[:cut_es], sample_weight=sw_d[:cut_es],
                    eval_set=[(Xd_tr[cut_es + gap_es:], wv_tr[cut_es + gap_es:])],
                    eval_sample_weight=[sw_d[cut_es + gap_es:]],
                    callbacks=[lgb.early_stopping(25, verbose=False)],
                )
                ld = _fit_decay_side_v2(Xd_tr, Xb_tr, sw_d, yl_b[tr_m], pz_l_b[tr_m], X_d_lgb[cal_m], X_b_rd[cal_m], watr_b[cal_m], sym_b[cal_m], rl_b[cal_m], cs_rl_b[cal_m], pz_l_b[cal_m], w_reg_d, r_cs_b, +1.0, True)
                sd = _fit_decay_side_v2(Xd_tr, Xb_tr, sw_d, ys_b[tr_m], pz_s_b[tr_m], X_d_lgb[cal_m], X_b_rd[cal_m], watr_b[cal_m], sym_b[cal_m], rs_b[cal_m], cs_rs_b[cal_m], pz_s_b[cal_m], w_reg_d, r_cs_b, -1.0, True)
                zl, pl, el = ld.score(X_new_bd_lgb[te_new_m], X_new_bd_rd[te_new_m], watr_new[te_new_m], sym_new[te_new_m], +1.0, True)
                zs, ps, es = sd.score(X_new_bd_lgb[te_new_m], X_new_bd_rd[te_new_m], watr_new[te_new_m], sym_new[te_new_m], -1.0, True)
                buf["zd_l"][te_new_m], buf["pd_l"][te_new_m], buf["ed_l"][te_new_m] = zl, pl, el
                buf["zd_s"][te_new_m], buf["pd_s"][te_new_m], buf["ed_s"][te_new_m] = zs, ps, es
        cur_t += step_ms
    del pbd, X_b_rd, X_d_lgb

    out = new_oos[["open_time", "symbol"]].copy()
    for c in cols_abd:
        out[c] = buf[c]
    out.to_parquet(out_cache, index=False)
    print(f"  [V7 Spec A/B/D on New30] Completed & cached {out.shape} in {time.time()-t0:.1f}s!", flush=True)
    return out


def build_specialist_i_us_bull_squeeze_long(cfg: QuantConfig) -> Tuple[pd.DataFrame, List[dict]]:
    """
    Specialist I (9th Specialist): US Regular-Session & Premarket-Breakout Macro Bull-Squeeze Long Engine.
    - Trains strictly on causal Bull-Squeeze Breakout candidate bars on core US equities:
        `09:00 - 14:30 NY` + `range_pos_4h >= 0.78` + `ret_3_watr >= 0.28` + `rvol >= 1.15`
        + Nasdaq/QQQ non-bearish tailwind (`qqq_ret_12_watr >= 0.0` or `macro_ndx_r1_atr >= 0.0`)
        + VIX non-spiking (`macro_vix_r1_z <= 0.65`) + positive taker buying (`ofi_3 > 0.04`).
    - Strictly gated by untouched pre-test calibration (`cal_m < t_test_start - 6.5h`):
      ONLY opens `longGate = 1.0` when pre-test calibration proves `val_ic >= 0.050`, `val_tail_bps >= +28.0 bps`, and `val_tail_win >= 0.55`!
    - Scores ALL 57 US Equities (27 core + 30 dynamic PIT) zero-leakage in each OOS fold.
    """
    sc_cache = PIT_DIR / "specialist_i_bull_squeeze_long_scores.parquet"
    lg_cache = PIT_DIR / "specialist_i_bull_squeeze_long_logs.json"
    if sc_cache.exists() and lg_cache.exists():
        print("  [V7 Spec-I Bull Squeeze Long] Loaded cached scores & fold logs.", flush=True)
        return pd.read_parquet(sc_cache), json.loads(lg_cache.read_text(encoding="utf-8"))

    t0 = time.time()
    v3_dir = cfg.data_dir / "pure_binance_v3"
    core_p = pd.read_parquet(v3_dir / "labeled_panel_v3_hybrid_52yahoo_1m_depth30.parquet")
    core_eq = core_p[core_p["asset_class"] == "US_Equity"].copy()
    new_eq = pd.read_parquet(PIT_DIR / "new30_labeled_hybrid_v5_panel.parquet")

    need_cols = sorted(list(set(EQUITY_TREND_G_FEATURES + ["open_time", "symbol", "wave_atr_pct", "vol_regime_24h", "net_ret_long", "rvol_2h", "tod_rvol_7d", "range_pos_4h", "ret_3_watr", "ofi_3", "qqq_ret_12_watr", "macro_ndx_r1_atr", "macro_vix_r1_z"])))
    df = pd.concat([
        core_eq[need_cols].assign(_is_core=True),
        new_eq[need_cols].assign(_is_core=False),
    ], ignore_index=True).sort_values(["open_time", "symbol"]).reset_index(drop=True)

    day_ms = 24 * 3600 * 1000
    embargo_ms = EMBARGO_BARS_5M * 5 * 60 * 1000
    jul15_ms = int(pd.Timestamp("2026-07-15", tz="UTC").timestamp() * 1000)
    sep27_ms = int(pd.Timestamp("2026-09-27", tz="UTC").timestamp() * 1000)

    ny_dt = pd.to_datetime(df["open_time"], unit="ms", utc=True).dt.tz_convert("America/New_York")
    ny_mins = (ny_dt.dt.hour * 60 + ny_dt.dt.minute).values
    is_wkday = (ny_dt.dt.dayofweek < 5).values
    watr_all = df["wave_atr_pct"].values.astype("float64")
    vreg_all = df["vol_regime_24h"].values.astype("float64")

    rvol = np.maximum(df["rvol_2h"].values, df["tod_rvol_7d"].values)
    bull_macro = (df["qqq_ret_12_watr"].values >= 0.0) | (df["macro_ndx_r1_atr"].values >= 0.0)
    vix_calm = (df["macro_vix_r1_z"].values <= 0.65)

    bull_cand = (
        is_wkday
        & (ny_mins >= 510) & (ny_mins < 885)
        & (watr_all >= 0.0028) & (vreg_all <= 2.75)
        & (df["range_pos_4h"].values >= 0.78)
        & (df["ret_3_watr"].values >= 0.28)
        & (rvol >= 1.15)
        & (df["ofi_3"].values > 0.04)
        & bull_macro
        & vix_calm
    )

    rl_all = df["net_ret_long"].values
    valid_l = ~np.isnan(rl_all)
    y_rz_l = np.clip(rl_all / np.clip(watr_all, 0.0030, 0.0350), -4.5, 5.5).astype("float32")
    yl_win = (rl_all > 0.0012).astype("float32")

    ot = df["open_time"].values
    sym_all = df["symbol"].values
    is_core = df["_is_core"].values

    X_brk = np.nan_to_num(df[EQUITY_TREND_G_FEATURES].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    from build_and_train_v3_pure_binance import OB_DEPTH_MASK_COLS
    pre_jul = (ot < jul15_ms)
    for j, col in enumerate(EQUITY_TREND_G_FEATURES):
        if col in OB_DEPTH_MASK_COLS:
            X_brk[pre_jul, j] = np.nan

    zi_l = np.full(len(df), np.nan, dtype="float32")
    pi_l = np.full(len(df), np.nan, dtype="float32")
    ei_l = np.full(len(df), np.nan, dtype="float32")

    step_ms = cfg.retrain_step_days * day_ms
    cal_ms = 18 * day_ms
    max_ts = int(ot.max())
    fold_logs = []
    fold_idx = 0
    cur_t = sep27_ms

    while cur_t < max_ts:
        end_t = min(cur_t + step_ms, max_ts + 1)
        cal_t = cur_t - cal_ms
        tr_cut = cal_t - embargo_ms

        tr_m = is_core & bull_cand & valid_l & (ot < tr_cut)
        cal_m = is_core & bull_cand & valid_l & (ot >= cal_t) & (ot < (cur_t - embargo_ms))
        te_m = bull_cand & (ot >= cur_t) & (ot < end_t)

        rec = {
            "fold": fold_idx, "assetClass": "US_Equity",
            "testStart": pd.to_datetime(cur_t, unit="ms", utc=True).strftime("%Y-%m-%d"),
            "testEnd": pd.to_datetime(end_t - 1, unit="ms", utc=True).strftime("%Y-%m-%d"),
            "trainSamples": int(tr_m.sum()), "calSamples": int(cal_m.sum()),
            "longValIC": 0.0, "longValBps": -20.0, "longValWin": 0.0, "longGate": 0.0,
        }
        if te_m.sum() > 0 and tr_m.sum() >= 350 and cal_m.sum() >= 40:
            sw = np.exp(-np.maximum(0.0, (tr_cut - ot[tr_m]) / float(day_ms)) / 50.0).astype("float32")
            mod = _fit_dual_family_trend_side_v5(
                X_brk[tr_m], sw, yl_win[tr_m], y_rz_l[tr_m],
                X_brk[cal_m], watr_all[cal_m], sym_all[cal_m], rl_all[cal_m], y_rz_l[cal_m],
                True, 701 + fold_idx,
            )
            # Enforce strict Bull-Squeeze pre-test gate (`val_ic >= 0.050` & `val_tail_bps >= 28.0` & `val_tail_win >= 0.55`)
            strict_gate = 1.00 if (mod.val_ic >= 0.050 and mod.val_tail_bps >= 28.0 and mod.val_tail_win >= 0.55) else 0.0
            mod.gate_weight = strict_gate
            zl, pl, el = mod.score(X_brk[te_m], watr_all[te_m], sym_all[te_m], True)
            zi_l[te_m], pi_l[te_m], ei_l[te_m] = zl, pl, el
            rec.update({
                "longValIC": round(mod.val_ic, 4),
                "longValBps": round(mod.val_tail_bps, 1),
                "longValWin": round(mod.val_tail_win, 4),
                "longGate": strict_gate,
            })
        print(f"  [V7 Spec-I Bull Squeeze] Fold {fold_idx} ({rec['testStart']}..{rec['testEnd']}): tr={rec['trainSamples']}, cal={rec['calSamples']}, valIC={rec['longValIC']}, valBps={rec['longValBps']}, gate={rec['longGate']}", flush=True)
        fold_logs.append(rec)
        fold_idx += 1
        cur_t += step_ms

    out_m = (ot >= sep27_ms)
    out_df = df.loc[out_m, ["open_time", "symbol"]].copy()
    out_df["zi_l"] = zi_l[out_m]
    out_df["pi_l"] = pi_l[out_m]
    out_df["ei_l"] = ei_l[out_m]
    out_df.to_parquet(sc_cache, index=False)
    lg_cache.write_text(json.dumps(fold_logs, indent=2), encoding="utf-8")
    print(f"  [V7 Spec-I Bull Squeeze Long] Saved {out_df.shape} in {time.time()-t0:.1f}s!", flush=True)
    return out_df, fold_logs


def simulate_v7_ablation_20x(
    grid: pd.DataFrame,
    meta_logs: dict,
    cfg: QuantConfig,
    start_utc: str = "2026-10-01",
    mode: str = "isolated_kelly_sprint",
    use_breakeven_shield: bool = False,
    be_shield_mode: str = "wide_stop_135bps",  # "wide_stop_135bps" or "all_115bps"
    use_spec_i_long: bool = False,
    abd_new_consensus_only: bool = True,
    core_eq_syms: Optional[set] = None,
    thresh_scale: float = 1.00,
) -> Tuple[pd.DataFrame, pd.DataFrame, dict]:
    start_ms = int(pd.Timestamp(start_utc, tz="UTC").timestamp() * 1000)
    df = grid[(grid["open_time"] >= start_ms) & (grid["asset_class"] == "US_Equity")].sort_values(["open_time", "symbol"]).reset_index(drop=True)

    day_ms = 86400 * 1000
    reg_lut = _build_pretest_regime_weight_lookup(meta_logs)

    reg_lut["D"] = []
    for row in meta_logs.get("specialistD_TimeDecay_30Sym", []):
        t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
        t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
        if row["assetClass"] != "US_Equity":
            continue
        wl = float(np.clip(row.get("longValIC", 0.0) / 0.05, 0.75, 1.45)) if (row.get("longGate", 0) > 0.5 and row.get("longValIC", 0) >= 0.038) else 0.0
        ws = float(np.clip(row.get("shortValIC", 0.0) / 0.045, 0.75, 1.45)) if (row.get("shortGate", 0) > 0.5 and row.get("shortValIC", 0) >= 0.038) else 0.0
        reg_lut["D"].append((t0, t1, "US_Equity", wl, ws))

    for key_code, meta_key in [
        ("E", "specialistE_52TickerMacro_1m_Depth30"),
        ("F", "specialistF_Decay_52TickerMacro_1m_Depth30"),
    ]:
        reg_lut[key_code] = []
        for row in meta_logs.get(meta_key, []):
            if row["assetClass"] != "US_Equity":
                continue
            t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
            t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
            wl = float(np.clip(row.get("longValIC", 0.0) / 0.055, 0.75, 1.40)) if (
                row.get("longGate", 0) > 0.5 and row.get("longValIC", 0.0) >= 0.065 and row.get("longValBps", 0.0) >= 35.0
            ) else 0.0
            ws = float(np.clip(row.get("shortValIC", 0.0) / 0.045, 0.80, 1.48)) if (
                row.get("shortGate", 0) > 0.5 and row.get("shortValIC", 0.0) >= 0.050 and row.get("shortValBps", 0.0) >= 25.0
            ) else 0.0
            reg_lut[key_code].append((t0, t1, "US_Equity", wl, ws))

    reg_lut["G4"] = []
    for row in meta_logs.get("specialistG_TrendBreakout", []):
        if row["assetClass"] != "US_Equity":
            continue
        t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
        t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
        wl = float(np.clip(row.get("longValIC", 0.0) / 0.055, 0.80, 1.42)) if row.get("longGate", 0) > 0.5 else 0.0
        ws = float(np.clip(row.get("shortValIC", 0.0) / 0.055, 0.80, 1.42)) if row.get("shortGate", 0) > 0.5 else 0.0
        reg_lut["G4"].append((t0, t1, "US_Equity", wl, ws))

    reg_lut["G5"] = []
    for row in meta_logs.get("specialistG5_DualFamilyTrend", []):
        if row["assetClass"] != "US_Equity":
            continue
        t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
        t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
        wl = float(np.clip(row.get("longValIC", 0.0) / 0.055, 0.80, 1.45)) if row.get("longGate", 0) > 0.5 else 0.0
        ws = float(np.clip(row.get("shortValIC", 0.0) / 0.055, 0.80, 1.45)) if row.get("shortGate", 0) > 0.5 else 0.0
        reg_lut["G5"].append((t0, t1, "US_Equity", wl, ws))

    reg_lut["I"] = []
    for row in meta_logs.get("specialistI_BullSqueezeLong", []):
        t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
        t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
        wl = float(np.clip(row.get("longValIC", 0.0) / 0.055, 0.85, 1.42)) if (use_spec_i_long and row.get("longGate", 0) > 0.5) else 0.0
        reg_lut["I"].append((t0, t1, "US_Equity", wl, 0.0))

    for k, log_key in [("A", "specialistA_5m_OI_Depth"), ("B", "specialistB_2YrExt_30Sym")]:
        filtered = []
        for row in meta_logs.get(log_key, []):
            if row["assetClass"] != "US_Equity":
                continue
            t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
            t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
            wl = float(np.clip(row.get("longValIC", 0.0) / 0.05, 0.70, 1.45)) if row.get("longGate", 0) > 0.5 else 0.0
            ws = float(np.clip(row.get("shortValIC", 0.0) / 0.045, 0.75, 1.45)) if row.get("shortGate", 0) > 0.5 else 0.0
            filtered.append((t0, t1, "US_Equity", wl, ws))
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
        "zi_l", "pi_l", "ei_l",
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
    be_shielded: Dict[str, bool] = {}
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
                be_shielded.pop(sym, None)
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
                be_shielded[sym] = False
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
                be_shielded.pop(sym, None)
                continue

            # Conservative intra-bar check: inspect PRIOR stop_price BEFORE updating peak_price or activating shields!
            hit_stop = (bl <= pos.stop_price) if pos.side == 1 else (bh >= pos.stop_price)
            if hit_stop:
                fill_px = min(bo, pos.stop_price) if pos.side == 1 else max(bo, pos.stop_price)
                gross_ret = pos.side * (fill_px - pos.entry_price) / pos.entry_price
                liq_fee = pos.notional * cfg.liq_clearance_fee if gross_ret <= -cfg.isolated_liq_move else 0.0
                slot_payout = max(0.0, pos.isolated_margin + pos.notional * gross_ret - pos.notional * half_cost - liq_fee)
                net_pnl = (slot_payout - pos.isolated_margin) - pos.entry_fee_paid
                free_cash += slot_payout
                last_exit_ts[sym] = ts
                if pos.trailing_active and gross_ret > 0:
                    reason = "TRAILING_PROFIT_TAKE"
                elif be_shielded.get(sym, False) and net_pnl >= 0:
                    reason = "BREAKEVEN_SHIELD_SAVE"
                else:
                    reason = "ATR_HARD_STOP"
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
                be_shielded.pop(sym, None)
                continue

            pos.peak_price = max(pos.peak_price, bh) if pos.side == 1 else min(pos.peak_price, bl)
            mfe_pct = pos.side * (pos.peak_price - pos.entry_price) / pos.entry_price
            be_lock = pos.entry_price * (1.0 + pos.side * (cfg.round_trip_cost * 1.35))

            # V7 Upgrade #1: Causal Pre-Trailing Break-Even Shield
            if use_breakeven_shield and (not pos.trailing_active) and (not be_shielded.get(sym, False)):
                if be_shield_mode == "wide_stop_135bps":
                    # Only shield wide-stop high-ATR positions (where Chandelier activation > 1.55%) once MFE reaches >= +1.35% (+24% on 20x)
                    should_arm = (pos.act_pct >= 0.0155) and (mfe_pct >= min(0.0135, pos.act_pct * 0.85))
                else:
                    should_arm = mfe_pct >= max(0.0115, min(pos.act_pct * 0.80, 0.0140))
                if should_arm:
                    be_shielded[sym] = True
                    if pos.side == 1:
                        pos.stop_price = max(pos.stop_price, be_lock)
                    else:
                        pos.stop_price = min(pos.stop_price, be_lock)

            if not pos.trailing_active and mfe_pct >= pos.act_pct:
                pos.trailing_active = True
            if pos.trailing_active:
                if mfe_pct >= 3.8 * pos.watr_eff:
                    cur_trail = pos.trail_tight_pct
                elif mfe_pct >= 2.6 * pos.watr_eff:
                    cur_trail = pos.watr_eff * 0.56
                else:
                    cur_trail = pos.trail_base_pct
                be_lock_tr = pos.entry_price * (1.0 + pos.side * (cfg.round_trip_cost * 1.25))
                if pos.side == 1:
                    pos.stop_price = max(pos.stop_price, max(be_lock_tr, pos.peak_price * (1.0 - cur_trail)))
                else:
                    pos.stop_price = min(pos.stop_price, min(be_lock_tr, pos.peak_price * (1.0 + cur_trail)))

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

        wa_l, wa_s = _lookup_regime_w(reg_lut["A"], ts, "US_Equity")
        wb_l, wb_s = _lookup_regime_w(reg_lut["B"], ts, "US_Equity")
        wc_l, wc_s = _lookup_regime_w(reg_lut["C"], ts, "US_Equity")
        wd_l, wd_s = _lookup_regime_w(reg_lut["D"], ts, "US_Equity")
        we_l, we_s = _lookup_regime_w(reg_lut["E"], ts, "US_Equity")
        wf_l, wf_s = _lookup_regime_w(reg_lut["F"], ts, "US_Equity")
        wg4_l, wg4_s = _lookup_regime_w(reg_lut["G4"], ts, "US_Equity")
        wg5_l, wg5_s = _lookup_regime_w(reg_lut["G5"], ts, "US_Equity")
        wi_l, _ = _lookup_regime_w(reg_lut["I"], ts, "US_Equity")

        n_active_eq_s = sum(1 for w in (wa_s, wb_s, wc_s, wd_s, we_s, wf_s, wg4_s, wg5_s) if w > 0)
        n_active_eq_l = sum(1 for w in (wa_l, wb_l, wc_l, wd_l, we_l, wf_l, wg4_l, wg5_l, wi_l) if w > 0)
        lone_s_mult = 1.0 + 0.0085 * max(0, n_active_eq_s - 1)
        lone_l_mult = 1.0 + 0.0085 * max(0, n_active_eq_l - 1)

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

            za_l, pa_l, ea_l, za_s, pa_s, ea_s = float(r[16]), float(r[17]), float(r[18]), float(r[19]), float(r[20]), float(r[21])
            zb_l, pb_l, eb_l, zb_s, pb_s, eb_s = float(r[22]), float(r[23]), float(r[24]), float(r[25]), float(r[26]), float(r[27])
            zc_l, pc_l, ec_l, zc_s, pc_s, ec_s = float(r[28]), float(r[29]), float(r[30]), float(r[31]), float(r[32]), float(r[33])
            zd_l, pd_l, ed_l, zd_s, pd_s, ed_s = float(r[34]), float(r[35]), float(r[36]), float(r[37]), float(r[38]), float(r[39])
            ze_l, pe_l, ee_l, ze_s, pe_s, ee_s = float(r[40]), float(r[41]), float(r[42]), float(r[43]), float(r[44]), float(r[45])
            zf_l, pf_l, ef_l, zf_s, pf_s, ef_s = float(r[46]), float(r[47]), float(r[48]), float(r[49]), float(r[50]), float(r[51])
            zg4_l, pg4_l, eg4_l, zg4_s, pg4_s, eg4_s = float(r[52]), float(r[53]), float(r[54]), float(r[55]), float(r[56]), float(r[57])
            zg5_l, pg5_l, eg5_l, zg5_s, pg5_s, eg5_s = float(r[58]), float(r[59]), float(r[60]), float(r[61]), float(r[62]), float(r[63])
            zi_lv, pi_lv, ei_lv = float(r[64]), float(r[65]), float(r[66])

            is_core_sym = True if (core_eq_syms is None or sym in core_eq_syms) else False
            min_ec_net = max(0.0007, 0.22 * watr_val)
            raw_long = []
            raw_short = []

            if r[7]:
                if (ofi3 > -0.28) and (m1_last > -0.60):
                    if wa_l > 0 and (not np.isnan(za_l)) and (2.30 * ts_sc <= za_l <= 2.75) and (pa_l >= 0.50) and (ea_l >= 0.0004):
                        raw_long.append((za_l, pa_l, ea_l, wa_l, False, 2.30 * ts_sc, is_core_sym))
                    if wb_l > 0 and (not np.isnan(zb_l)) and (2.30 * ts_sc <= zb_l <= 2.78) and (pb_l >= 0.50) and (eb_l >= 0.0004):
                        raw_long.append((zb_l, pb_l, eb_l, wb_l, False, 2.30 * ts_sc, is_core_sym))
                    if wc_l > 0 and (not np.isnan(zc_l)) and (zc_l >= 2.75 * ts_sc) and (pc_l >= 0.495) and (ec_l >= min_ec_net):
                        raw_long.append((zc_l, pc_l, ec_l, wc_l, False, 2.75 * ts_sc, is_core_sym))
                    if wd_l > 0 and (not np.isnan(zd_l)) and (2.30 * ts_sc <= zd_l <= 2.78) and (pd_l >= 0.50) and (ed_l >= 0.0004):
                        raw_long.append((zd_l, pd_l, ed_l, wd_l, False, 2.30 * ts_sc, is_core_sym))
                    if we_l > 0 and (not np.isnan(ze_l)) and (2.35 * ts_sc <= ze_l <= 2.78) and (pe_l >= 0.51) and (ee_l >= 0.0005):
                        raw_long.append((ze_l, pe_l, ee_l, we_l, False, 2.35 * ts_sc, True))
                    if wf_l > 0 and (not np.isnan(zf_l)) and (2.35 * ts_sc <= zf_l <= 2.78) and (pf_l >= 0.51) and (ef_l >= 0.0005):
                        raw_long.append((zf_l, pf_l, ef_l, wf_l, False, 2.35 * ts_sc, True))

                if (ofi3 < 0.22) and (m1_last < 0.58):
                    if wa_s > 0 and (not np.isnan(za_s)) and (2.60 * ts_sc <= za_s <= 3.85) and (pa_s >= 0.50) and (ea_s >= 0.0004):
                        raw_short.append((za_s, pa_s, ea_s, wa_s, False, 2.60 * ts_sc, is_core_sym))
                    if wb_s > 0 and (not np.isnan(zb_s)) and (2.55 * ts_sc <= zb_s <= 3.85) and (pb_s >= 0.50) and (eb_s >= 0.0004):
                        raw_short.append((zb_s, pb_s, eb_s, wb_s, False, 2.55 * ts_sc, is_core_sym))
                    if wc_s > 0 and (not np.isnan(zc_s)) and (zc_s >= 2.70 * ts_sc) and (pc_s >= 0.495) and (ec_s >= min_ec_net):
                        raw_short.append((zc_s, pc_s, ec_s, wc_s, False, 2.70 * ts_sc, is_core_sym))
                    if wd_s > 0 and (not np.isnan(zd_s)) and (2.60 * ts_sc <= zd_s <= 3.85) and (pd_s >= 0.50) and (ed_s >= 0.0004):
                        raw_short.append((zd_s, pd_s, ed_s, wd_s, False, 2.60 * ts_sc, is_core_sym))
                    if we_s > 0 and (not np.isnan(ze_s)) and (2.62 * ts_sc <= ze_s <= 3.85) and (pe_s >= 0.51) and (ee_s >= 0.0005):
                        raw_short.append((ze_s, pe_s, ee_s, we_s, False, 2.62 * ts_sc, True))
                    if wf_s > 0 and (not np.isnan(zf_s)) and (2.62 * ts_sc <= zf_s <= 3.85) and (pf_s >= 0.51) and (ef_s >= 0.0005):
                        raw_short.append((zf_s, pf_s, ef_s, wf_s, False, 2.62 * ts_sc, True))

            if wg4_l > 0 and (not np.isnan(zg4_l)) and (zg4_l >= 2.45 * ts_sc) and (pg4_l >= 0.53) and (eg4_l >= 0.0008) and (ofi3 > 0.06) and (m1_last > 0.0):
                raw_long.append((zg4_l, pg4_l, eg4_l, wg4_l, True, 2.45 * ts_sc, True))
            if wg4_s > 0 and (not np.isnan(zg4_s)) and (zg4_s >= 2.45 * ts_sc) and (pg4_s >= 0.53) and (eg4_s >= 0.0008) and (ofi3 < -0.06) and (m1_last < 0.0):
                raw_short.append((zg4_s, pg4_s, eg4_s, wg4_s, True, 2.45 * ts_sc, True))

            if wg5_l > 0 and (not np.isnan(zg5_l)) and (zg5_l >= 2.40 * ts_sc) and (pg5_l >= 0.53) and (eg5_l >= 0.0008) and (ofi3 > 0.06) and (m1_last > 0.0):
                raw_long.append((zg5_l, pg5_l, eg5_l, wg5_l, True, 2.40 * ts_sc, True))
            if wg5_s > 0 and (not np.isnan(zg5_s)) and (zg5_s >= 2.45 * ts_sc) and (pg5_s >= 0.53) and (eg5_s >= 0.0008) and (ofi3 < -0.06) and (m1_last < 0.0):
                raw_short.append((zg5_s, pg5_s, eg5_s, wg5_s, True, 2.45 * ts_sc, True))

            if wi_l > 0 and (not np.isnan(zi_lv)) and (zi_lv >= 2.42 * ts_sc) and (pi_lv >= 0.54) and (ei_lv >= 0.0008) and (ofi3 > 0.06) and (m1_last > 0.0):
                raw_long.append((zi_lv, pi_lv, ei_lv, wi_l, True, 2.42 * ts_sc, True))

            # If `abd_new_consensus_only` is True, on dynamic non-core stocks require >=1 primary 1m+52macro specialist vote (v[6]==True)
            if abd_new_consensus_only and (not is_core_sym):
                if not any(v[6] for v in raw_long):
                    raw_long = []
                if not any(v[6] for v in raw_short):
                    raw_short = []

            long_votes = [v for v in raw_long if (len(raw_long) >= 2 or v[0] >= v[5] * lone_l_mult)]
            short_votes = [v for v in raw_short if (len(raw_short) >= 2 or v[0] >= v[5] * lone_s_mult)]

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
            is_trend_vote = any(v[4] for v in votes)

            if side == 1:
                c_boost = 1.26 if n_v >= 2 else 1.00
                micro_macro_mult = 1.04 if (is_trend_vote or m1_rev > 0.12) else 1.00
            else:
                c_boost = 1.28 if n_v >= 3 else (1.22 if n_v >= 2 else 1.00)
                micro_macro_mult = 1.00
                if m1_rev < -0.10:
                    micro_macro_mult *= 1.03
                if vix_z18 > 0.80:
                    micro_macro_mult *= 1.03

            dir_z, prob, exp_net, reg_w, _, _, _ = best_v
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
    summary["minFreeCashUsd"] = round(float(eq_df["freeCash"].min()), 4) if not eq_df.empty else 100.0
    if not tr_df.empty:
        summary["longTrades"] = int((tr_df["side"] == "LONG").sum())
        summary["shortTrades"] = int((tr_df["side"] == "SHORT").sum())
        summary["meanHoldMins"] = round(float(tr_df["holdMins"].mean()), 1)
    return eq_df, tr_df, summary


def apply_pit_20m_mask(df_in: pd.DataFrame, pit_lut: pd.DataFrame, min_3d_vol_usd: float = 20_000_000.0) -> pd.DataFrame:
    oct1_ms = int(pd.Timestamp("2026-10-01", tz="UTC").timestamp() * 1000)
    df = df_in[df_in["open_time"] >= oct1_ms].copy()
    df["day_idx"] = (df["open_time"].values // 86_400_000).astype("int64")
    df = df.merge(pit_lut, on=["symbol", "day_idx"], how="left")

    pit_ok = (
        (df["pit_prev3d_qvol"].fillna(0.0).values >= min_3d_vol_usd)
        & (df["pit_age_days"].fillna(0).values >= 7)
        & df["is_nyse_nasdaq_spot"].values
    )
    block = (df["asset_class"].values == "US_Equity") & (~pit_ok)
    df.loc[block, "is_tradable_event"] = False
    for zc in ("zg_l", "zg_s", "zg5_l", "zg5_s", "zi_l"):
        if zc in df.columns:
            df.loc[block, zc] = np.nan
    return df.drop(columns=["day_idx", "pit_prev3d_qvol", "pit_age_days"])


def main():
    t0 = time.time()
    cfg = QuantConfig()

    # 1) Score dynamic 30 PIT stocks on Specialists A, B, D + train Specialist I (Bull-Squeeze Long)
    abd_new30 = score_new30_on_specialists_abd(cfg)
    spec_i_df, logs_i = build_specialist_i_us_bull_squeeze_long(cfg)

    # 2) Build V6 base grid vs Full-8-Specialist-Aligned grid
    grid_all, _, meta_v5, core_eq_syms = load_true_60sym_grid_with_real_bookdepth(cfg)
    meta_v7 = dict(meta_v5)
    meta_v7["specialistI_BullSqueezeLong"] = logs_i

    grid_base_v6 = grid_all.merge(spec_i_df, on=["open_time", "symbol"], how="left")

    # Inject A, B, D scores ONLY onto the non-core dynamic PIT stocks (core 27 already have exact A..D!)
    grid_full_abd = grid_base_v6.merge(
        abd_new30.rename(columns={c: f"{c}_new" for c in abd_new30.columns if c not in ("open_time", "symbol")}),
        on=["open_time", "symbol"],
        how="left",
    )
    is_new_sym = ~grid_full_abd["symbol"].isin(core_eq_syms)
    for c in [col for col in abd_new30.columns if col not in ("open_time", "symbol")]:
        grid_full_abd.loc[is_new_sym, c] = grid_full_abd.loc[is_new_sym, f"{c}_new"].astype("float32")
        grid_full_abd = grid_full_abd.drop(columns=[f"{c}_new"])

    pit_1d = pd.read_parquet(PIT_DIR / "all_216_equities_1d_pit.parquet")
    pit_1d["day_idx"] = (pit_1d["open_time"].values // 86_400_000).astype("int64")
    pit_lut = pit_1d[["symbol", "day_idx", "pit_prev3d_qvol", "pit_age_days"]].drop_duplicates(subset=["symbol", "day_idx"])

    oos_v6_grid = apply_pit_20m_mask(grid_base_v6, pit_lut, 20e6)
    oos_abd_grid = apply_pit_20m_mask(grid_full_abd, pit_lut, 20e6)

    ablations = [
        ("0_V6_Baseline_PIT20M", oos_v6_grid, False, "wide_stop_135bps", False),
        ("1A_BreakEvenShield_WideStop135bps", oos_v6_grid, True, "wide_stop_135bps", False),
        ("1B_BreakEvenShield_All115bps", oos_v6_grid, True, "all_115bps", False),
        ("2_Full8SpecABD_ConsensusNewStocks", oos_abd_grid, False, "wide_stop_135bps", False),
        ("3_SpecI_BullSqueezeLong_Only", oos_v6_grid, False, "wide_stop_135bps", True),
        ("4_ShieldWide135_Plus_Full8SpecABD", oos_abd_grid, True, "wide_stop_135bps", False),
        ("5_ShieldWide135_Plus_SpecI_Long", oos_v6_grid, True, "wide_stop_135bps", True),
        ("6_AllThree_Combined_V7", oos_abd_grid, True, "wide_stop_135bps", True),
    ]

    print("\n================ V7 STRICT COMPONENT ABLATION MATRIX (100.00 USDT RESET, 2026-10-01 -> 2026-12-17) ================", flush=True)
    ab_res = {}
    for name, g_df, use_be, be_m, use_si in ablations:
        eq_df, tr_df, rep = simulate_v7_ablation_20x(
            g_df, meta_v7, cfg, start_utc="2026-10-01",
            mode="isolated_kelly_sprint",
            use_breakeven_shield=use_be,
            be_shield_mode=be_m,
            use_spec_i_long=use_si,
            abd_new_consensus_only=True,
            core_eq_syms=core_eq_syms,
        )
        be_saves = int((tr_df["exitReason"] == "BREAKEVEN_SHIELD_SAVE").sum()) if not tr_df.empty else 0
        ab_res[name] = {
            "finalEquity": rep["finalEquity"],
            "totalReturnPct": rep["totalReturnPct"],
            "winRatePct": rep["winRatePct"],
            "totalTrades": rep["totalTrades"],
            "longTrades": rep.get("longTrades", 0),
            "shortTrades": rep.get("shortTrades", 0),
            "breakevenSaves": be_saves,
            "profitFactor": rep["profitFactor"],
            "maxDrawdownPct": rep["maxDrawdownPct"],
            "sharpeAnnual": rep["sharpeAnnual"],
            "isolatedLiqCount": rep["isolatedLiqCount"],
            "minFreeCashUsd": rep["minFreeCashUsd"],
        }
        print(
            f"  {name:32s} | Eq=${rep['finalEquity']:8.2f} | WR={rep['winRatePct']:5.2f}% ({rep['totalTrades']:2d}tr: {rep.get('longTrades',0)}L/{rep.get('shortTrades',0)}S, BE_Save={be_saves}) | "
            f"PF={rep['profitFactor']:5.2f} | DD={rep['maxDrawdownPct']:6.2f}% | Sharpe={rep['sharpeAnnual']:4.2f} | Liq={rep['isolatedLiqCount']}",
            flush=True,
        )

    (PIT_DIR / "v7_ablation_matrix.json").write_text(json.dumps(ab_res, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nCompleted V7 ablation matrix in {time.time()-t0:.1f}s!", flush=True)


if __name__ == "__main__":
    main()
