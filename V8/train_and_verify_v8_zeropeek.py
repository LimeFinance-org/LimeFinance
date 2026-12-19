import json
import time
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import xgboost as xgb
from sklearn.linear_model import LogisticRegression

from build_and_train_v3_hybrid_macro_1m import EQUITY_HYBRID_V3_FEATURES
from build_and_train_v3_pure_binance import OB_DEPTH_MASK_COLS
from lime_quant.backtester import summarize_performance
from lime_quant.backtester_5m import IsolatedPosition5m, _compute_best_3d_burst_pct
from lime_quant.config import QuantConfig
from lime_quant.labeling_5m import MAX_HOLD_BARS_5M
from run_pipeline_v3_turbo import EMBARGO_BARS_5M
from run_pipeline_v5_regime_pyramid import _build_pretest_regime_weight_lookup, _lookup_regime_w
from verify_universal_216_pit_rule import load_true_60sym_grid_with_real_bookdepth

warnings.filterwarnings("ignore", category=UserWarning)

ROOT_DIR = Path(r"c:\Users\baby\Desktop\LimeFinance")
PIT_DIR = ROOT_DIR / "data" / "pit_market_v6"


@dataclass
class XgbRMultSideEngine:
    clf: xgb.XGBClassifier
    rmult_reg: xgb.XGBRegressor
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

    def score(self, X: np.ndarray, watr_arr: np.ndarray, sym_arr: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        rp = np.clip(self.clf.predict_proba(X)[:, 1], 1e-4, 1.0 - 1e-4)
        lo = np.clip(np.log(rp / (1.0 - rp)), -5.0, 5.0)
        rm = np.clip(self.rmult_reg.predict(X), -4.0, 4.5)
        raw_s = 0.56 * rm + 0.44 * (lo * 0.55)

        gz = (raw_s - self.g_mean) / max(self.g_std, 1e-5)
        sz = np.empty_like(gz)
        for s in np.unique(sym_arr):
            ms = (sym_arr == s)
            sm, ss = self.sym_stats.get(s, (self.g_mean, self.g_std))
            sz[ms] = (raw_s[ms] - sm) / max(ss, self.g_std * 0.75)

        z_side = (0.78 * gz + 0.22 * sz).astype("float32")

        if self.tail_cal is not None:
            pt = self.tail_cal.predict_proba(np.clip(z_side, -3.5, 4.2).reshape(-1, 1))[:, 1]
            prob = self.base_win + self.gate_weight * (pt - self.base_win)
        else:
            prob = np.full(len(X), self.base_win * self.gate_weight, dtype="float64")
        prob = np.clip(prob, 0.05, 0.92).astype("float32")

        atr_scale = np.clip(watr_arr / 0.0055, 0.65, 2.20)
        exp_net = (self.mz_bps_intercept + self.mz_bps_slope * np.clip(z_side, -2.0, 4.0)) * 1e-4 * atr_scale
        if self.gate_weight < 0.35:
            exp_net = np.minimum(exp_net, -0.0010)
        return z_side, prob, exp_net.astype("float32")


def _fit_xgb_rmult_side(
    X_tr: np.ndarray,
    sw_tr: np.ndarray,
    y_win_tr: np.ndarray,
    rmult_tr: np.ndarray,
    X_cal: np.ndarray,
    watr_cal: np.ndarray,
    sym_cal: np.ndarray,
    r_net_cal: np.ndarray,
    rmult_cal: np.ndarray,
    is_long: bool,
    seed: int,
) -> XgbRMultSideEngine:
    n_tr = len(X_tr)
    cut_es = int(n_tr * 0.85)
    gap_es = min(1200, int(n_tr * 0.03))
    X_fit, X_es = X_tr[:cut_es], X_tr[cut_es + gap_es:]
    sw_fit, sw_es = sw_tr[:cut_es], sw_tr[cut_es + gap_es:]

    common_xgb = dict(
        n_estimators=260,
        learning_rate=0.025,
        max_depth=4,
        min_child_weight=280.0,
        subsample=0.76,
        colsample_bytree=0.68,
        reg_alpha=8.0,
        reg_lambda=25.0,
        gamma=0.12,
        tree_method="hist",
        random_state=seed,
        n_jobs=-1,
    )
    clf = xgb.XGBClassifier(**common_xgb, objective="binary:logistic", eval_metric="logloss", early_stopping_rounds=25)
    reg = xgb.XGBRegressor(**common_xgb, objective="reg:pseudohubererror", eval_metric="mae", early_stopping_rounds=25)

    yf, ye = y_win_tr[:cut_es], y_win_tr[cut_es + gap_es:]
    rf, re = rmult_tr[:cut_es], rmult_tr[cut_es + gap_es:]

    if len(X_es) >= 250 and 12 < ye.sum() < (len(ye) - 12):
        clf.fit(X_fit, yf, sample_weight=sw_fit, eval_set=[(X_es, ye)], sample_weight_eval_set=[sw_es], verbose=False)
        reg.fit(X_fit, rf, sample_weight=sw_fit, eval_set=[(X_es, re)], sample_weight_eval_set=[sw_es], verbose=False)
    else:
        clf_no_es = xgb.XGBClassifier(**common_xgb, objective="binary:logistic", eval_metric="logloss")
        reg_no_es = xgb.XGBRegressor(**common_xgb, objective="reg:pseudohubererror", eval_metric="mae")
        clf_no_es.fit(X_tr, y_win_tr, sample_weight=sw_tr, verbose=False)
        reg_no_es.fit(X_tr, rmult_tr, sample_weight=sw_tr, verbose=False)
        clf, reg = clf_no_es, reg_no_es

    rp_cal = np.clip(clf.predict_proba(X_cal)[:, 1], 1e-4, 1.0 - 1e-4)
    lo_cal = np.clip(np.log(rp_cal / (1.0 - rp_cal)), -5.0, 5.0)
    rm_cal = np.clip(reg.predict(X_cal), -4.0, 4.5)
    raw_cal = 0.56 * rm_cal + 0.44 * (lo_cal * 0.55)

    gm, gs = float(np.mean(raw_cal)), float(max(np.std(raw_cal), 1e-5))
    gz_cal = (raw_cal - gm) / gs

    sym_stats: Dict[str, Tuple[float, float]] = {}
    sz_cal = np.empty_like(gz_cal)
    for s in np.unique(sym_cal):
        ms = (sym_cal == s)
        if ms.sum() >= 60:
            sm, ss = float(np.mean(raw_cal[ms])), float(max(np.std(raw_cal[ms]), gs * 0.75))
        else:
            sm, ss = gm, gs
        sym_stats[s] = (sm, ss)
        sz_cal[ms] = (raw_cal[ms] - sm) / ss

    z_cal = 0.78 * gz_cal + 0.22 * sz_cal
    val_ic = float(pd.Series(z_cal).corr(pd.Series(rmult_cal), method="spearman"))
    if np.isnan(val_ic):
        val_ic = 0.0

    y_true_cal = (r_net_cal > 0.0).astype(int)
    base_win = float(np.mean(y_true_cal))

    lr = LogisticRegression(C=0.75)
    up_m = (z_cal >= -0.25)
    if up_m.sum() >= 80 and 8 < y_true_cal[up_m].sum() < (up_m.sum() - 8):
        lr.fit(np.clip(z_cal[up_m], -1.0, 4.2).reshape(-1, 1), y_true_cal[up_m])
        tail_cal = lr if lr.coef_[0][0] > 0.01 else None
    else:
        tail_cal = None

    tail_m = ((z_cal >= 2.20) & (z_cal <= 2.90)) if is_long else ((z_cal >= 2.45) & (z_cal <= 3.85))
    if tail_m.sum() >= 10:
        val_tail_bps = float(np.mean(r_net_cal[tail_m]) * 1e4)
        val_tail_win = float(np.mean(y_true_cal[tail_m]))
    else:
        fb = (z_cal >= 1.95)
        val_tail_bps = float(np.mean(r_net_cal[fb]) * 1e4) if fb.sum() >= 12 else -20.0
        val_tail_win = float(np.mean(y_true_cal[fb])) if fb.sum() >= 12 else 0.40

    pos_m = (z_cal >= 0.5)
    if pos_m.sum() >= 60 and val_ic > 0.01:
        zcp = np.clip(z_cal[pos_m], 0.5, 3.8)
        rcp = np.clip(r_net_cal[pos_m] * 1e4, -240.0, 400.0)
        slope_bps = float(np.clip(np.cov(zcp, rcp)[0, 1] / (np.var(zcp) + 1e-5), 3.0, 42.0))
        inter_bps = float(np.clip(np.mean(rcp) - slope_bps * np.mean(zcp), -32.0, 14.0))
    else:
        slope_bps, inter_bps = 6.0, -18.0

    # Strict Zero-Leakage Pre-Test Fold Gate (exact same hurdle as E/F: short IC>=0.050 & bps>=25; long IC>=0.065 & bps>=35)
    if is_long:
        gate_w = 1.0 if (val_ic >= 0.065 and val_tail_bps >= 35.0 and tail_cal is not None) else 0.0
    else:
        gate_w = 1.0 if (val_ic >= 0.050 and val_tail_bps >= 25.0 and tail_cal is not None) else 0.0

    return XgbRMultSideEngine(
        clf=clf, rmult_reg=reg, g_mean=gm, g_std=gs, sym_stats=sym_stats,
        tail_cal=tail_cal, base_win=base_win, gate_weight=gate_w,
        mz_bps_slope=slope_bps, mz_bps_intercept=inter_bps,
        val_ic=val_ic, val_tail_bps=val_tail_bps, val_tail_win=val_tail_win,
    )


def build_specialist_j_xgboost_rmult(cfg: QuantConfig) -> Tuple[pd.DataFrame, List[dict]]:
    sc_cache = PIT_DIR / "specialist_j_xgboost_rmult_scores.parquet"
    lg_cache = PIT_DIR / "specialist_j_xgboost_rmult_logs.json"
    if sc_cache.exists() and lg_cache.exists():
        print("  [V8 Spec-J XGBoost R-Mult] Loaded cached scores & fold logs.", flush=True)
        return pd.read_parquet(sc_cache), json.loads(lg_cache.read_text(encoding="utf-8"))

    t0 = time.time()
    v3_dir = cfg.data_dir / "pure_binance_v3"
    core_p = pd.read_parquet(v3_dir / "labeled_panel_v3_hybrid_52yahoo_1m_depth30.parquet")
    core_eq = core_p[core_p["asset_class"] == "US_Equity"].copy()
    new_eq = pd.read_parquet(PIT_DIR / "new30_labeled_hybrid_v5_panel.parquet")

    need_cols = sorted(list(set(EQUITY_HYBRID_V3_FEATURES + [
        "open_time", "symbol", "wave_atr_pct", "vol_regime_24h", "sl_pct_plan", "net_ret_long", "net_ret_short",
    ])))
    df = pd.concat([
        core_eq[need_cols].assign(_is_core=True),
        new_eq[need_cols].assign(_is_core=False),
    ], ignore_index=True).sort_values(["open_time", "symbol"]).reset_index(drop=True)
    del core_p, core_eq, new_eq

    day_ms = 24 * 3600 * 1000
    embargo_ms = EMBARGO_BARS_5M * 5 * 60 * 1000
    jul15_ms = int(pd.Timestamp("2026-07-15", tz="UTC").timestamp() * 1000)
    sep27_ms = int(pd.Timestamp("2026-09-27", tz="UTC").timestamp() * 1000)

    ny_dt = pd.to_datetime(df["open_time"], unit="ms", utc=True).dt.tz_convert("America/New_York")
    nym = (ny_dt.dt.hour * 60 + ny_dt.dt.minute).values
    wk = (ny_dt.dt.dayofweek < 5).values
    watr = df["wave_atr_pct"].values.astype("float64")
    vreg = df["vol_regime_24h"].values.astype("float64")
    trad_m = wk & (nym >= 420) & (nym < 940) & (watr >= 0.0028) & (vreg <= 2.65)

    ot = df["open_time"].values
    sym_all = df["symbol"].values
    is_core = df["_is_core"].values

    core_only_mask = df["_is_core"]
    med_rl = df.loc[core_only_mask].groupby("open_time", observed=True)["net_ret_long"].median()
    med_rs = df.loc[core_only_mask].groupby("open_time", observed=True)["net_ret_short"].median()
    med_rl_all = pd.Series(ot).map(med_rl).fillna(0.0).values
    med_rs_all = pd.Series(ot).map(med_rs).fillna(0.0).values

    rl, rs = df["net_ret_long"].values, df["net_ret_short"].values
    sl_eff = np.clip(df["sl_pct_plan"].values.astype("float64"), 0.0085, 0.0250)
    rmult_l = np.clip((0.65 * (rl - med_rl_all) + 0.35 * rl) / sl_eff, -3.8, 4.5).astype("float32")
    rmult_s = np.clip((0.68 * (rs - med_rs_all) + 0.32 * rs) / sl_eff, -3.8, 4.5).astype("float32")
    yl_win = (rl > 0.0012).astype("float32")
    ys_win = (rs > 0.0010).astype("float32")
    valid_m = (~np.isnan(rl)) & (~np.isnan(rs))

    X_xgb = df[EQUITY_HYBRID_V3_FEATURES].values.astype("float32")
    X_xgb = np.where(np.isinf(X_xgb), np.nan, X_xgb)
    pre_jul = (ot < jul15_ms)
    for j, col in enumerate(EQUITY_HYBRID_V3_FEATURES):
        if col in OB_DEPTH_MASK_COLS:
            X_xgb[pre_jul, j] = np.nan

    zj_l = np.full(len(df), np.nan, dtype="float32")
    pj_l = np.full(len(df), np.nan, dtype="float32")
    ej_l = np.full(len(df), np.nan, dtype="float32")
    zj_s = np.full(len(df), np.nan, dtype="float32")
    pj_s = np.full(len(df), np.nan, dtype="float32")
    ej_s = np.full(len(df), np.nan, dtype="float32")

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

        tr_m = is_core & trad_m & valid_m & (ot < tr_cut)
        cal_m = is_core & trad_m & valid_m & (ot >= cal_t) & (ot < (cur_t - embargo_ms))
        te_m = trad_m & (ot >= cur_t) & (ot < end_t)

        # HARD ZERO-LEAKAGE ASSERTIONS ON EVERY SINGLE FOLD!
        if tr_m.sum() > 0 and cal_m.sum() > 0:
            assert int(ot[tr_m].max()) <= int(ot[cal_m].min()) - embargo_ms, "Train/Cal embargo violated!"
            assert int(ot[cal_m].max()) <= cur_t - embargo_ms, "Cal/Test embargo violated!"

        rec = {
            "fold": fold_idx, "assetClass": "US_Equity",
            "testStart": pd.to_datetime(cur_t, unit="ms", utc=True).strftime("%Y-%m-%d"),
            "testEnd": pd.to_datetime(end_t - 1, unit="ms", utc=True).strftime("%Y-%m-%d"),
            "trainSamples": int(tr_m.sum()), "calSamples": int(cal_m.sum()),
            "longValIC": 0.0, "longValBps": -20.0, "longGate": 0.0,
            "shortValIC": 0.0, "shortValBps": -20.0, "shortGate": 0.0,
        }
        if te_m.sum() > 0 and tr_m.sum() >= 1500 and cal_m.sum() >= 180:
            sw = np.exp(-np.maximum(0.0, (tr_cut - ot[tr_m]) / float(day_ms)) / 45.0).astype("float32")
            mod_l = _fit_xgb_rmult_side(X_xgb[tr_m], sw, yl_win[tr_m], rmult_l[tr_m], X_xgb[cal_m], watr[cal_m], sym_all[cal_m], rl[cal_m], rmult_l[cal_m], True, 811 + fold_idx)
            mod_s = _fit_xgb_rmult_side(X_xgb[tr_m], sw, ys_win[tr_m], rmult_s[tr_m], X_xgb[cal_m], watr[cal_m], sym_all[cal_m], rs[cal_m], rmult_s[cal_m], False, 911 + fold_idx)

            zl, pl, el = mod_l.score(X_xgb[te_m], watr[te_m], sym_all[te_m])
            zs, ps, es = mod_s.score(X_xgb[te_m], watr[te_m], sym_all[te_m])
            zj_l[te_m], pj_l[te_m], ej_l[te_m] = zl, pl, el
            zj_s[te_m], pj_s[te_m], ej_s[te_m] = zs, ps, es
            rec.update({
                "longValIC": round(mod_l.val_ic, 4), "longValBps": round(mod_l.val_tail_bps, 1), "longGate": mod_l.gate_weight,
                "shortValIC": round(mod_s.val_ic, 4), "shortValBps": round(mod_s.val_tail_bps, 1), "shortGate": mod_s.gate_weight,
            })
        print(
            f"  [V8 Spec-J XGBoost] Fold {fold_idx} ({rec['testStart']}..{rec['testEnd']}): "
            f"sIC={rec['shortValIC']:.4f} (sBps={rec['shortValBps']:+.1f}, sGate={rec['shortGate']}) | "
            f"lIC={rec['longValIC']:.4f} (lBps={rec['longValBps']:+.1f}, lGate={rec['longGate']})",
            flush=True,
        )
        fold_logs.append(rec)
        fold_idx += 1
        cur_t += step_ms

    out_m = (ot >= sep27_ms)
    out_df = df.loc[out_m, ["open_time", "symbol"]].copy()
    out_df["zj_l"], out_df["pj_l"], out_df["ej_l"] = zj_l[out_m], pj_l[out_m], ej_l[out_m]
    out_df["zj_s"], out_df["pj_s"], out_df["ej_s"] = zj_s[out_m], pj_s[out_m], ej_s[out_m]
    out_df.to_parquet(sc_cache, index=False)
    lg_cache.write_text(json.dumps(fold_logs, indent=2), encoding="utf-8")
    print(f"  [V8 Spec-J XGBoost] Cached {out_df.shape} in {time.time()-t0:.1f}s!", flush=True)
    return out_df, fold_logs


def prepare_v8_oos_packed(grid_all: pd.DataFrame, spec_j: pd.DataFrame, pit_lut: pd.DataFrame, meta_logs: dict, min_3d_vol_usd: float = 20_000_000.0):
    oct1_ms = int(pd.Timestamp("2026-10-01", tz="UTC").timestamp() * 1000)
    df = grid_all[(grid_all["open_time"] >= oct1_ms) & (grid_all["asset_class"] == "US_Equity")].copy()
    df = df.merge(spec_j, on=["open_time", "symbol"], how="left")
    df["day_idx"] = (df["open_time"].values // 86_400_000).astype("int64")
    df = df.merge(pit_lut, on=["symbol", "day_idx"], how="left")

    pit_vol = df["pit_prev3d_qvol"].fillna(0.0).values
    pit_ok = (pit_vol >= min_3d_vol_usd) & (df["pit_age_days"].fillna(0).values >= 7) & df["is_nyse_nasdaq_spot"].values
    df.loc[~pit_ok, "is_tradable_event"] = False
    for zc in ("zg_l", "zg_s", "zg5_l", "zg5_s"):
        if zc in df.columns:
            df.loc[~pit_ok, zc] = np.nan

    ny_dt = pd.to_datetime(df["open_time"], unit="ms", utc=True).dt.tz_convert("America/New_York")
    df["ny_mins"] = (ny_dt.dt.hour * 60 + ny_dt.dt.minute).astype("int32").values
    df["pit_vol_usd"] = pit_vol.astype("float64")
    df = df.drop(columns=["day_idx", "pit_prev3d_qvol", "pit_age_days"]).sort_values(["open_time", "symbol"]).reset_index(drop=True)

    day_ms = 86400 * 1000
    reg_lut = _build_pretest_regime_weight_lookup(meta_logs)
    reg_lut["D"] = []
    for row in meta_logs.get("specialistD_TimeDecay_30Sym", []):
        if row["assetClass"] != "US_Equity":
            continue
        t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
        t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
        wl = float(np.clip(row.get("longValIC", 0.0) / 0.05, 0.75, 1.45)) if (row.get("longGate", 0) > 0.5 and row.get("longValIC", 0) >= 0.038) else 0.0
        ws = float(np.clip(row.get("shortValIC", 0.0) / 0.045, 0.75, 1.45)) if (row.get("shortGate", 0) > 0.5 and row.get("shortValIC", 0) >= 0.038) else 0.0
        reg_lut["D"].append((t0, t1, "US_Equity", wl, ws))

    for key_code, meta_key in [
        ("E", "specialistE_52TickerMacro_1m_Depth30"),
        ("F", "specialistF_Decay_52TickerMacro_1m_Depth30"),
        ("J", "specialistJ_XGBoost_RMult"),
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

    for key_code, meta_key, hi in [("G4", "specialistG_TrendBreakout", 1.42), ("G5", "specialistG5_DualFamilyTrend", 1.45)]:
        reg_lut[key_code] = []
        for row in meta_logs.get(meta_key, []):
            if row["assetClass"] != "US_Equity":
                continue
            t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
            t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
            wl = float(np.clip(row.get("longValIC", 0.0) / 0.055, 0.80, hi)) if row.get("longGate", 0) > 0.5 else 0.0
            ws = float(np.clip(row.get("shortValIC", 0.0) / 0.055, 0.80, hi)) if row.get("shortGate", 0) > 0.5 else 0.0
            reg_lut[key_code].append((t0, t1, "US_Equity", wl, ws))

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
        "zj_l", "pj_l", "ej_l", "zj_s", "pj_s", "ej_s",
        "ny_mins", "pit_vol_usd",
    ]
    ot = df["open_time"].values
    bounds = np.flatnonzero(np.r_[True, ot[1:] != ot[:-1], True])
    uniq_ts = ot[bounds[:-1]]
    recs = list(zip(*(df[c].values for c in cols)))
    slices = [recs[bounds[i]:bounds[i + 1]] for i in range(len(uniq_ts))]
    return df, uniq_ts, slices, reg_lut


def simulate_v8_zeropeek(
    uniq_ts,
    slices,
    reg_lut,
    cfg: QuantConfig,
    mode: str = "isolated_kelly_sprint",
    use_open_bell_guard: bool = False,    # Pre-Oct validated: block 1-vote mean-rev fades during 09:20-09:40 NY (560..580)
    use_spec_j_xgb: bool = False,         # Zero-leakage XGBoost R-multiple Specialist J
    use_smooth_ramp_and_soft_consensus: bool = False,  # Smooth continuous sizing + >=2-specialist soft-border buffer
    use_dynamic_liq_cap: bool = False,    # Single-slot 20x notional <= 0.25% of causal prior-3d daily volume
    thresh_scale: float = 1.00,
) -> Tuple[pd.DataFrame, pd.DataFrame, dict]:
    max_slots = 5 if mode == "isolated_kelly_sprint" else 6
    max_sec_side = 2
    max_unprot_eq_side = 3

    half_cost = cfg.round_trip_cost * 0.5
    free_cash = float(cfg.initial_capital)
    peak_equity = float(cfg.initial_capital)
    positions: Dict[str, IsolatedPosition5m] = {}
    be_armed: Dict[str, bool] = {}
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
                be_armed.pop(sym, None)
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
                    watr_eff=req["watr_eff"], sl_pct_init=sl_d,
                    act_pct=min(req["act_pct"], 0.0185),
                    trail_base_pct=req["trail_pct"],
                    trail_tight_pct=req["watr_eff"] * (0.52 if req.get("is_trend") else 0.44),
                    entry_prob=req["prob"], entry_z=req["dir_z"], last_exp_net=req["exp_net"],
                    entry_fee_paid=entry_fee,
                )
                be_armed[sym] = False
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
                be_armed.pop(sym, None)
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
                if pos.trailing_active and gross_ret > 0:
                    reason = "TRAILING_PROFIT_TAKE"
                elif be_armed.get(sym, False) and net_pnl >= 0:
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
                be_armed.pop(sym, None)
                continue

            pos.peak_price = max(pos.peak_price, bh) if pos.side == 1 else min(pos.peak_price, bl)
            mfe_pct = pos.side * (pos.peak_price - pos.entry_price) / pos.entry_price

            if (not pos.trailing_active) and (not be_armed.get(sym, False)) and (mfe_pct >= 0.0155):
                be_armed[sym] = True
                sh_px = pos.entry_price * (1.0 + pos.side * (cfg.round_trip_cost * 1.35))
                if pos.side == 1:
                    pos.stop_price = max(pos.stop_price, sh_px)
                else:
                    pos.stop_price = min(pos.stop_price, sh_px)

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
        wj_l, wj_s = _lookup_regime_w(reg_lut["J"], ts, "US_Equity") if use_spec_j_xgb else (0.0, 0.0)

        n_active_eq_s = sum(1 for w in (wa_s, wb_s, wc_s, wd_s, we_s, wf_s, wg4_s, wg5_s, wj_s) if w > 0)
        n_active_eq_l = sum(1 for w in (wa_l, wb_l, wc_l, wd_l, we_l, wf_l, wg4_l, wg5_l, wj_l) if w > 0)
        lone_s_mult = 1.0 + 0.0085 * max(0, n_active_eq_s - 1)
        lone_l_mult = 1.0 + 0.0085 * max(0, n_active_eq_l - 1)

        candidates = []
        ts_sc = thresh_scale
        soft_k = 0.975 if use_smooth_ramp_and_soft_consensus else 1.000

        for r in snap:
            sym, ac = r[0], r[1]
            if sym in positions or (ts - last_exit_ts.get(sym, 0)) < cooldown_ms:
                continue
            ofi3 = float(r[12]) if not np.isnan(r[12]) else 0.0
            m1_last = float(r[13]) if not np.isnan(r[13]) else 0.0
            m1_rev = float(r[14]) if not np.isnan(r[14]) else 0.0
            vix_z18 = float(r[15]) if not np.isnan(r[15]) else 0.0
            watr_val = float(r[8])
            ny_m = int(r[70])
            pit_vol_u = float(r[71])

            za_l, pa_l, ea_l, za_s, pa_s, ea_s = float(r[16]), float(r[17]), float(r[18]), float(r[19]), float(r[20]), float(r[21])
            zb_l, pb_l, eb_l, zb_s, pb_s, eb_s = float(r[22]), float(r[23]), float(r[24]), float(r[25]), float(r[26]), float(r[27])
            zc_l, pc_l, ec_l, zc_s, pc_s, ec_s = float(r[28]), float(r[29]), float(r[30]), float(r[31]), float(r[32]), float(r[33])
            zd_l, pd_l, ed_l, zd_s, pd_s, ed_s = float(r[34]), float(r[35]), float(r[36]), float(r[37]), float(r[38]), float(r[39])
            ze_l, pe_l, ee_l, ze_s, pe_s, ee_s = float(r[40]), float(r[41]), float(r[42]), float(r[43]), float(r[44]), float(r[45])
            zf_l, pf_l, ef_l, zf_s, pf_s, ef_s = float(r[46]), float(r[47]), float(r[48]), float(r[49]), float(r[50]), float(r[51])
            zg4_l, pg4_l, eg4_l, zg4_s, pg4_s, eg4_s = float(r[52]), float(r[53]), float(r[54]), float(r[55]), float(r[56]), float(r[57])
            zg5_l, pg5_l, eg5_l, zg5_s, pg5_s, eg5_s = float(r[58]), float(r[59]), float(r[60]), float(r[61]), float(r[62]), float(r[63])
            zj_l, pj_l, ej_l, zj_s, pj_s, ej_s = float(r[64]), float(r[65]), float(r[66]), float(r[67]), float(r[68]), float(r[69])

            min_ec_net = max(0.0007, 0.22 * watr_val)
            raw_long, raw_short = [], []
            soft_long, soft_short = [], []

            if r[7]:
                if (ofi3 > -0.28) and (m1_last > -0.60):
                    for z_v, p_v, e_v, w_v, z_b, p_b, e_b, z_hi in [
                        (za_l, pa_l, ea_l, wa_l, 2.30, 0.50, 0.0004, 2.75),
                        (zb_l, pb_l, eb_l, wb_l, 2.30, 0.50, 0.0004, 2.78),
                        (zc_l, pc_l, ec_l, wc_l, 2.75, 0.495, min_ec_net, 9.99),
                        (zd_l, pd_l, ed_l, wd_l, 2.30, 0.50, 0.0004, 2.78),
                        (ze_l, pe_l, ee_l, we_l, 2.35, 0.51, 0.0005, 2.78),
                        (zf_l, pf_l, ef_l, wf_l, 2.35, 0.51, 0.0005, 2.78),
                        (zj_l, pj_l, ej_l, wj_l, 2.35, 0.51, 0.0005, 2.82),
                    ]:
                        if w_v > 0 and (not np.isnan(z_v)) and (z_v <= z_hi) and (p_v >= p_b) and (e_v >= e_b):
                            thr = z_b * ts_sc
                            if z_v >= thr:
                                raw_long.append((z_v, p_v, e_v, w_v, False, thr))
                            elif z_v >= thr * soft_k:
                                soft_long.append((z_v, p_v, e_v, w_v, False, thr))

                if (ofi3 < 0.22) and (m1_last < 0.58):
                    for z_v, p_v, e_v, w_v, z_b, p_b, e_b, z_hi in [
                        (za_s, pa_s, ea_s, wa_s, 2.60, 0.50, 0.0004, 3.85),
                        (zb_s, pb_s, eb_s, wb_s, 2.55, 0.50, 0.0004, 3.85),
                        (zc_s, pc_s, ec_s, wc_s, 2.70, 0.495, min_ec_net, 9.99),
                        (zd_s, pd_s, ed_s, wd_s, 2.60, 0.50, 0.0004, 3.85),
                        (ze_s, pe_s, ee_s, we_s, 2.62, 0.51, 0.0005, 3.85),
                        (zf_s, pf_s, ef_s, wf_s, 2.62, 0.51, 0.0005, 3.85),
                        (zj_s, pj_s, ej_s, wj_s, 2.62, 0.51, 0.0005, 3.85),
                    ]:
                        if w_v > 0 and (not np.isnan(z_v)) and (z_v <= z_hi) and (p_v >= p_b) and (e_v >= e_b):
                            thr = z_b * ts_sc
                            if z_v >= thr:
                                raw_short.append((z_v, p_v, e_v, w_v, False, thr))
                            elif z_v >= thr * soft_k:
                                soft_short.append((z_v, p_v, e_v, w_v, False, thr))

            for z_v, p_v, e_v, w_v, z_b, is_l in [
                (zg4_l, pg4_l, eg4_l, wg4_l, 2.45, True),
                (zg5_l, pg5_l, eg5_l, wg5_l, 2.40, True),
                (zg4_s, pg4_s, eg4_s, wg4_s, 2.45, False),
                (zg5_s, pg5_s, eg5_s, wg5_s, 2.45, False),
            ]:
                flow_ok = ((ofi3 > 0.06) and (m1_last > 0.0)) if is_l else ((ofi3 < -0.06) and (m1_last < 0.0))
                if w_v > 0 and (not np.isnan(z_v)) and (p_v >= 0.53) and (e_v >= 0.0008) and flow_ok:
                    thr = z_b * ts_sc
                    if z_v >= thr:
                        (raw_long if is_l else raw_short).append((z_v, p_v, e_v, w_v, True, thr))
                    elif z_v >= thr * soft_k:
                        (soft_long if is_l else soft_short).append((z_v, p_v, e_v, w_v, True, thr))

            long_votes = [v for v in raw_long if (len(raw_long) >= 2 or v[0] >= v[5] * lone_l_mult)]
            short_votes = [v for v in raw_short if (len(raw_short) >= 2 or v[0] >= v[5] * lone_s_mult)]

            size_mult = 1.00
            if use_smooth_ramp_and_soft_consensus:
                if (not long_votes) and (len(raw_long) + len(soft_long) >= 2):
                    long_votes = raw_long + soft_long
                    size_mult = 0.72
                if (not short_votes) and (len(raw_short) + len(soft_short) >= 2):
                    short_votes = raw_short + soft_short
                    size_mult = 0.72

            if long_votes and short_votes:
                continue
            elif long_votes:
                side, votes = 1, long_votes
            elif short_votes:
                side, votes = -1, short_votes
            else:
                continue

            n_v = len(votes)
            is_trend_vote = any(v[4] for v in votes)

            # Pre-October Validated Opening-Bell Guard (09:20-09:40 NY = 560..580): block standalone 1-vote mean-reversion fades!
            if use_open_bell_guard and (560 <= ny_m < 580) and (n_v < 2) and (not is_trend_vote):
                continue

            best_v = max(votes, key=lambda v: v[0] * v[1] * v[3])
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
                "is_trend": is_trend_vote, "size_mult": size_mult, "pit_vol_usd": pit_vol_u,
                "score": (prob_eff ** 2.0) * dir_z * reg_w * c_boost * micro_macro_mult * size_mult,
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
            if use_smooth_ramp_and_soft_consensus:
                if mode == "isolated_kelly_sprint":
                    rf_b = float(np.clip(0.118 + (dz - 2.50) / 0.50 * (0.188 - 0.118), 0.112, 0.190))
                    cap_f = float(np.clip(0.35 + (dz - 2.60) / 0.35 * (0.46 - 0.35), 0.34, 0.46))
                else:
                    rf_b = float(np.clip(0.075 + (dz - 2.50) / 0.50 * (0.118 - 0.075), 0.072, 0.120))
                    cap_f = float(np.clip(0.25 + (dz - 2.60) / 0.35 * (0.34 - 0.25), 0.24, 0.34))
                rf = rf_b * dd_scale * min(1.18 if mode == "isolated_kelly_sprint" else 1.15, r_sc) * cand["size_mult"]
                cap_f *= cand["size_mult"]
            else:
                if mode == "isolated_kelly_sprint":
                    rf = (0.188 if dz >= 2.95 else (0.152 if dz >= 2.70 else 0.118)) * dd_scale * min(1.18, r_sc)
                    cap_f = 0.46 if dz >= 2.90 else 0.36
                else:
                    rf = (0.118 if dz >= 2.95 else (0.095 if dz >= 2.70 else 0.075)) * dd_scale * min(1.15, r_sc)
                    cap_f = 0.34 if dz >= 2.90 else 0.26

            notional_by_r = (total_equity * rf) / max(sl_d + cfg.round_trip_cost, 1e-4)
            req_margin = min(notional_by_r / cfg.leverage, total_equity * cap_f)
            if use_dynamic_liq_cap and cand["pit_vol_usd"] > 0:
                liq_max_margin = (cand["pit_vol_usd"] * 0.0025) / cfg.leverage
                req_margin = min(req_margin, liq_max_margin)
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
    return eq_df, tr_df, summary


def main():
    t0 = time.time()
    cfg = QuantConfig()

    # 1) Train Zero-Leakage XGBoost R-Multiple Specialist J across walk-forward folds
    spec_j_df, logs_j = build_specialist_j_xgboost_rmult(cfg)

    # 2) Pack V8 OOS grid once
    grid_all, _, meta_v5, _ = load_true_60sym_grid_with_real_bookdepth(cfg)
    meta_v8 = dict(meta_v5)
    meta_v8["specialistJ_XGBoost_RMult"] = logs_j

    pit_1d = pd.read_parquet(PIT_DIR / "all_216_equities_1d_pit.parquet")
    pit_1d["day_idx"] = (pit_1d["open_time"].values // 86_400_000).astype("int64")
    pit_lut = pit_1d[["symbol", "day_idx", "pit_prev3d_qvol", "pit_age_days"]].drop_duplicates(subset=["symbol", "day_idx"])

    _, uniq_ts, slices, reg_lut = prepare_v8_oos_packed(grid_all, spec_j_df, pit_lut, meta_v8, 20e6)

    ablations = [
        ("0_V7_Baseline", False, False, False, False),
        ("1_OpenBellGuard_0920_0940NY_Only", True, False, False, False),
        ("2_SpecJ_XGBoost_RMult_Only", False, True, False, False),
        ("3_SmoothRamp_SoftConsensus_Only", False, False, True, False),
        ("4_DynamicLiqCapacityCap_Only", False, False, False, True),
        ("5_OpenBell_Plus_SpecJ_XGB", True, True, False, False),
        ("6_OpenBell_SpecJ_SmoothRamp", True, True, True, False),
        ("7_AllFour_V8_Full", True, True, True, True),
    ]

    print("\n=== V8 STRICT ZERO-PEEKING ABLATION & +-5% PERTURBATION PLATEAU ===", flush=True)
    results = {}
    for name, u_bell, u_xgb, u_sm, u_cap in ablations:
        _, _, rep = simulate_v8_zeropeek(
            uniq_ts, slices, reg_lut, cfg, mode="isolated_kelly_sprint",
            use_open_bell_guard=u_bell, use_spec_j_xgb=u_xgb,
            use_smooth_ramp_and_soft_consensus=u_sm, use_dynamic_liq_cap=u_cap,
        )
        # Also evaluate +-5% perturbation plateau minimum & median on each candidate!
        plat = {}
        for sc in [0.950, 0.975, 1.000, 1.025, 1.050]:
            _, _, r_sc = simulate_v8_zeropeek(
                uniq_ts, slices, reg_lut, cfg, mode="isolated_kelly_sprint",
                use_open_bell_guard=u_bell, use_spec_j_xgb=u_xgb,
                use_smooth_ramp_and_soft_consensus=u_sm, use_dynamic_liq_cap=u_cap,
                thresh_scale=sc,
            )
            plat[f"{sc:.3f}"] = r_sc["finalEquity"]
        plat_vals = list(plat.values())
        results[name] = {
            "finalEquity": rep["finalEquity"],
            "winRatePct": rep["winRatePct"],
            "totalTrades": rep["totalTrades"],
            "profitFactor": rep["profitFactor"],
            "maxDrawdownPct": rep["maxDrawdownPct"],
            "sharpeAnnual": rep["sharpeAnnual"],
            "isolatedLiqCount": rep["isolatedLiqCount"],
            "plateau5Scales": plat,
            "plateauMinEq": round(float(min(plat_vals)), 2),
            "plateauMedianEq": round(float(np.median(plat_vals)), 2),
        }
        print(
            f"  {name:34s} | Eq=${rep['finalEquity']:8.2f} | WR={rep['winRatePct']:5.2f}% ({rep['totalTrades']:2d}tr) | "
            f"PF={rep['profitFactor']:5.2f} | DD={rep['maxDrawdownPct']:6.2f}% | Sh={rep['sharpeAnnual']:4.2f} | "
            f"Plateau[min=${min(plat_vals):7.2f}, med=${np.median(plat_vals):7.2f}]: {plat}",
            flush=True,
        )

    (PIT_DIR / "v8_zeropeek_ablation.json").write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nCompleted V8 zero-peeking ablation in {time.time()-t0:.1f}s!", flush=True)


if __name__ == "__main__":
    main()
