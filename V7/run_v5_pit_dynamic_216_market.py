import concurrent.futures
import json
import time
import urllib.parse
import warnings
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import lightgbm as lgb
import numpy as np
import pandas as pd
import requests
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import RobustScaler

from build_and_train_v3_hybrid_macro_1m import (
    CRYPTO_HYBRID_V3_FEATURES,
    EQUITY_HYBRID_V3_FEATURES,
    HYBRID_V3_NEW_EQUITY_COLS,
    TEACHER_V3_COLS,
    _fetch_yahoo_60m_730d,
    run_hybrid_v3_wf,
)
from build_and_train_v3_pure_binance import OB_DEPTH_MASK_COLS, _fit_pure_side
from lime_quant.backtester import summarize_performance
from lime_quant.config import QuantConfig
from lime_quant.features_5m import EQUITY_5M_FEATURES, SECTOR_TO_ID, _compute_single_symbol_5m
from lime_quant.labeling_5m import MAX_HOLD_BARS_5M, _simulate_vectorized_5m_trailing
from run_pipeline_v3_turbo import EMBARGO_BARS_5M, EXPANDED_30_SYMBOLS
from run_v5_bonferroni_and_pure_crypto_benchmark import build_full_8spec_v5_grid, simulate_v5_sidak_8spec_20x
from train_and_verify_v4_trend_and_antifit import (
    CRYPTO_TREND_G_FEATURES,
    EQUITY_TREND_G_FEATURES,
    _fit_trend_side,
)
from train_and_verify_v5_dual_family_trend_reversal import _fit_dual_family_trend_side_v5

warnings.filterwarnings("ignore", category=UserWarning)
EPS = 1e-9

SCRATCH = Path(r"C:\Users\baby\.gemini\antigravity\brain\15a4c872-8d95-4a08-9637-c88fafc43d25\scratch")
PIT_DIR = Path(r"c:\Users\baby\Desktop\LimeFinance\data\pit_market_v6")

NEW_PIT_SECTOR_MAP: Dict[str, str] = {
    "TSMUSDT": "Semis_AI",
    "LITEUSDT": "Semis_AI",
    "AAOIUSDT": "Semis_AI",
    "AXTIUSDT": "Semis_AI",
    "WDCUSDT": "Semis_AI",
    "DELLUSDT": "Semis_AI",
    "QCOMUSDT": "Semis_AI",
    "COHRUSDT": "Semis_AI",
    "ARMUSDT": "Semis_AI",
    "GLWUSDT": "Semis_AI",
    "PENGUSDT": "Semis_AI",
    "SMCIUSDT": "Semis_AI",
    "CRDOUSDT": "Semis_AI",
    "SKHYUSDT": "Semis_AI",
    "APPUSDT": "Cloud_Software",
    "GTLBUSDT": "Cloud_Software",
    "NFLXUSDT": "BigTech",
    "COSTUSDT": "BigTech",
    "TTWOUSDT": "BigTech",
    "IRENUSDT": "Fintech_Crypto",
    "BMNRUSDT": "Fintech_Crypto",
    "STRCUSDT": "Fintech_Crypto",
    "BITOUSDT": "Fintech_Crypto",
    "BSPUSDT": "Fintech_Crypto",
    "SPCXUSDT": "Energy_Space_Bio",
    "ANTUSDT": "BigTech",
    "MRNAUSDT": "Energy_Space_Bio",
    "FLNCUSDT": "Energy_Space_Bio",
    "EWYUSDT": "Semis_AI",
    "EWZUSDT": "Energy_Space_Bio",
}

# Binance synthetic / pre-IPO / non-US-single-stock thematic tickers without direct SEC single-stock spot arbitrage
SYNTHETIC_OR_NON_US_STOCK = {
    "SPCXUSDT", "ANTUSDT", "SKHYUSDT", "BSPUSDT", "STRCUSDT", "EWYUSDT", "EWZUSDT", "BITOUSDT"
}


def build_new30_labeled_hybrid_panel(cfg: QuantConfig) -> pd.DataFrame:
    cache_p = PIT_DIR / "new30_labeled_hybrid_v5_panel.parquet"
    if cache_p.exists():
        d = pd.read_parquet(cache_p)
        if len(d) > 400_000:
            print(f"  [PIT-New30 Panel] Loaded cached {d.shape} panel.", flush=True)
            return d

    t0 = time.time()
    v3_dir = cfg.data_dir / "pure_binance_v3"
    core_panel = pd.read_parquet(v3_dir / "labeled_panel_v3_hybrid_52yahoo_1m_depth30.parquet")

    meta_clean = json.loads((PIT_DIR / "clean_new_pit_symbols.json").read_text(encoding="utf-8"))
    new_syms: List[str] = meta_clean["clean_new_symbols"]

    print(f"  [PIT-New30 Panel] Building causal 5m + 1m + OI/LS + BookDepth + Yahoo-Teacher features for {len(new_syms)} new PIT equities...", flush=True)
    raw_frames = []
    depth_map = []
    micro_frames = []
    fr_frames = []

    for sym in new_syms:
        p5 = PIT_DIR / f"{sym}_5m_mardec.parquet"
        if not p5.exists():
            continue
        d5 = pd.read_parquet(p5)
        if len(d5) < 500:
            continue
        if "ob_depth_10_usd" in d5.columns:
            d_dep = d5[["open_time", "ob_depth_10_usd"]].copy()
            d_dep["symbol"] = sym
            depth_map.append(d_dep)
        d_feat = _compute_single_symbol_5m(d5)
        sec = NEW_PIT_SECTOR_MAP.get(sym, "Other")
        d_feat["asset_class"] = "US_Equity"
        d_feat["sector"] = sec
        d_feat["sector_id"] = np.int32(SECTOR_TO_ID.get(sec, 7))
        d_feat["is_crypto"] = np.float32(0.0)
        raw_frames.append(d_feat)

        p1 = PIT_DIR / f"{sym}_1m_micro5m.parquet"
        if p1.exists():
            micro_frames.append(pd.read_parquet(p1))

        pfr = PIT_DIR / f"{sym}_funding.parquet"
        if pfr.exists():
            fdf = pd.read_parquet(pfr)
            fdf = fdf.rename(columns={"fundingTime": "funding_time"})
            fdf["funding_bps"] = (fdf["fundingRate"].astype("float32") * 1e4).astype("float32")
            fr_frames.append(fdf[["symbol", "funding_time", "funding_bps"]])

    new_df = pd.concat(raw_frames, ignore_index=True).sort_values(["open_time", "symbol"]).reset_index(drop=True)

    # 1) Session encoding (DST-aware America/New_York)
    uniq_ts = pd.DataFrame({"open_time": new_df["open_time"].unique()})
    ny_dt = pd.to_datetime(uniq_ts["open_time"], unit="ms", utc=True).dt.tz_convert("America/New_York")
    ny_mins = ny_dt.dt.hour * 60 + ny_dt.dt.minute
    is_wkday = (ny_dt.dt.dayofweek < 5)
    ang = 2.0 * np.pi * ny_mins / 1440.0
    uniq_ts["sin_ny_time"] = np.sin(ang).astype("float32")
    uniq_ts["cos_ny_time"] = np.cos(ang).astype("float32")
    uniq_ts["is_us_open_hour"] = (is_wkday & (ny_mins >= 570) & (ny_mins < 630)).astype("float32")
    uniq_ts["is_us_regular"] = (is_wkday & (ny_mins >= 570) & (ny_mins < 960)).astype("float32")
    uniq_ts["is_us_premarket"] = (is_wkday & (ny_mins >= 240) & (ny_mins < 570)).astype("float32")
    uniq_ts["is_us_afterhours"] = (is_wkday & (ny_mins >= 960) & (ny_mins < 1200)).astype("float32")
    uniq_ts["is_weekend_or_closed"] = ((~is_wkday) | (ny_mins >= 1200) | (ny_mins < 240)).astype("float32")
    new_df = new_df.merge(uniq_ts, on="open_time", how="left")

    # 2) Benchmark & Core Sector Peer Lead-Lag from Core Panel (strictly causal at exact 5m open_time!)
    for ref_sym, prefix in [("QQQUSDT", "qqq"), ("SPYUSDT", "spy"), ("BTCUSDT", "btc")]:
        ref_sub = core_panel.loc[
            core_panel["symbol"] == ref_sym,
            ["open_time", "ret_3_watr", "ret_12_watr", "ofi_6", "raw_ret_12"],
        ].drop_duplicates(subset=["open_time"]).rename(columns={
            "ret_3_watr": f"{prefix}_ret_3_watr",
            "ret_12_watr": f"{prefix}_ret_12_watr",
            "ofi_6": f"{prefix}_ofi_6",
            "raw_ret_12": f"{prefix}_raw_ret_12",
        })
        new_df = new_df.merge(ref_sub, on="open_time", how="left")
        for col in [f"{prefix}_ret_3_watr", f"{prefix}_ret_12_watr", f"{prefix}_ofi_6", f"{prefix}_raw_ret_12"]:
            new_df[col] = new_df[col].fillna(0.0).astype("float32")

    core_eq = core_panel[core_panel["asset_class"] == "US_Equity"]
    sec_ref = (
        core_eq.groupby(["open_time", "sector"], observed=True)[["raw_ret_3", "raw_ret_12", "ofi_6"]]
        .mean()
        .reset_index()
        .rename(columns={
            "raw_ret_3": "sector_peer_ret_3",
            "raw_ret_12": "sector_peer_ret_12",
            "ofi_6": "sector_peer_ofi_6",
        })
    )
    new_df = new_df.merge(sec_ref, on=["open_time", "sector"], how="left")
    for col in ("sector_peer_ret_3", "sector_peer_ret_12", "ofi_6"):
        if col in new_df.columns:
            new_df[col] = new_df[col].fillna(0.0).astype("float32")
    for col in ("sector_peer_ret_3", "sector_peer_ret_12", "sector_peer_ofi_6"):
        new_df[col] = new_df[col].fillna(0.0).astype("float32")

    new_df["rel_to_sector_3_watr"] = ((new_df["raw_ret_3"] - new_df["sector_peer_ret_3"]) / (new_df["wave_atr_pct"] + EPS)).astype("float32")
    new_df["rel_to_sector_12_watr"] = ((new_df["raw_ret_12"] - new_df["sector_peer_ret_12"]) / (new_df["wave_atr_pct"] + EPS)).astype("float32")
    new_df["rel_to_bench_12_watr"] = ((new_df["raw_ret_12"] - new_df["qqq_raw_ret_12"]) / (new_df["wave_atr_pct"] + EPS)).astype("float32")

    # 3) Merge BookDepth USD + 1m Micro-Exhaustion + Settled Funding Rate
    if depth_map:
        new_df = new_df.merge(pd.concat(depth_map, ignore_index=True), on=["symbol", "open_time"], how="left")
    else:
        new_df["ob_depth_10_usd"] = np.nan

    if micro_frames:
        mdf1 = pd.concat(micro_frames, ignore_index=True).drop_duplicates(subset=["symbol", "open_time"])
        new_df = new_df.merge(mdf1, on=["symbol", "open_time"], how="left")
    for c in ("m1_ofi_rev", "m1_last1_ofi", "m1_high_low_time_skew", "m1_signed_vol_imb"):
        if c not in new_df.columns:
            new_df[c] = np.float32(0.0)
        else:
            new_df[c] = new_df[c].fillna(0.0).astype("float32")
    if "m1_climax_vol_share" not in new_df.columns:
        new_df["m1_climax_vol_share"] = np.float32(0.20)
    else:
        new_df["m1_climax_vol_share"] = new_df["m1_climax_vol_share"].fillna(0.20).astype("float32")

    new_df = new_df.sort_values(["symbol", "open_time"]).reset_index(drop=True)
    jul15_ms = int(pd.Timestamp("2026-07-15", tz="UTC").timestamp() * 1000)
    g_sym = new_df.groupby("symbol", sort=False)
    new_df["m1_ofi_rev_ema3"] = g_sym["m1_ofi_rev"].transform(lambda s: s.ewm(span=3, adjust=False).mean()).astype("float32")
    new_df["ob_imb_02_ema3"] = g_sym["ob_imb_02"].transform(lambda s: s.ewm(span=3, adjust=False).mean()).fillna(0.0).astype("float32")
    new_df["ob_imb_10_ema6"] = g_sym["ob_imb_10"].transform(lambda s: s.ewm(span=6, adjust=False).mean()).fillna(0.0).astype("float32")
    new_df["ob_slope_near_far"] = (new_df["ob_imb_02"].fillna(0.0) - new_df["ob_imb_20"].fillna(0.0)).astype("float32")
    new_df["ob_support_stretch_score"] = (-new_df["vwap_stretch_4h"] * new_df["ob_imb_10_ema6"]).clip(-10.0, 10.0).astype("float32")
    new_df["ob_wall_shift_15m"] = g_sym["ob_imb_10"].transform(lambda s: s - s.shift(3)).fillna(0.0).astype("float32")

    log_depth = np.log1p(np.maximum(0.0, new_df["ob_depth_10_usd"].fillna(0.0).values))
    new_df["_ld"] = np.where(new_df["open_time"].values >= jul15_ms, log_depth, np.nan)
    new_df["ob_depth_usd_z6h"] = new_df.groupby("symbol", sort=False)["_ld"].transform(
        lambda s: ((s - s.rolling(72, min_periods=24).mean()) / (s.rolling(72, min_periods=24).std() + 0.05)).clip(-5.0, 5.0)
    ).fillna(0.0).astype("float32")
    new_df = new_df.drop(columns=["_ld"])

    new_df["bar_close_ms"] = new_df["open_time"].astype("int64") + np.int64(300_000)
    if fr_frames:
        fr_all = pd.concat(fr_frames, ignore_index=True).drop_duplicates(subset=["symbol", "funding_time"]).sort_values("funding_time")
        fr_all["funding_z_3d"] = fr_all.groupby("symbol")["funding_bps"].transform(
            lambda s: ((s - s.rolling(9, min_periods=3).mean()) / (s.rolling(9, min_periods=3).std() + 0.05)).clip(-6.0, 6.0)
        ).fillna(0.0).astype("float32")
        new_df = pd.merge_asof(
            new_df.sort_values("bar_close_ms"),
            fr_all[["funding_time", "symbol", "funding_bps", "funding_z_3d"]],
            left_on="bar_close_ms",
            right_on="funding_time",
            by="symbol",
            direction="backward",
        ).drop(columns=["funding_time"])
    else:
        new_df["funding_bps"] = np.float32(0.0)
        new_df["funding_z_3d"] = np.float32(0.0)
    new_df["funding_bps"] = new_df["funding_bps"].fillna(0.0).astype("float32")
    new_df["funding_z_3d"] = new_df["funding_z_3d"].fillna(0.0).astype("float32")

    # 4) Yahoo 2-Yr Pre-March-2026 Teacher + Macro Alignment (`ext_avail_ms <= bar_close_ms`)
    s_ext = pd.read_parquet(v3_dir / "yahoo_2yr_45stocks_v3.parquet")
    m_ext = pd.read_parquet(v3_dir / "yahoo_2yr_7macro_v3.parquet")
    min_bin_ts = int(core_panel["open_time"].min())
    pre_cutoff_ms = min_bin_ts - 24 * 3600 * 1000

    tr_ext = s_ext[
        (s_ext["ext_open_ms"] < pre_cutoff_ms)
        & (~s_ext["symbol"].isin(["SPYUSDT", "QQQUSDT"]))
    ].dropna(subset=["ext_fwd4_cs_z"]).copy()
    X_tr_ext = np.nan_to_num(tr_ext[TEACHER_V3_COLS].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    y_tr_ext = tr_ext["ext_fwd4_cs_z"].values.astype("float32")

    t_lgb = lgb.LGBMRegressor(
        n_estimators=260, learning_rate=0.025, num_leaves=14, max_depth=4,
        min_child_samples=320, colsample_bytree=0.70, subsample=0.76, subsample_freq=1,
        reg_alpha=5.0, reg_lambda=15.0, objective="huber", alpha=1.15,
        random_state=42, n_jobs=-1, verbose=-1,
    )
    t_lgb.fit(X_tr_ext, y_tr_ext)
    t_ridge = make_pipeline(RobustScaler(), Ridge(alpha=7500.0))
    t_ridge.fit(X_tr_ext, y_tr_ext)

    # Fetch 730d 60m Yahoo history for new PIT tickers
    existing_y_syms = set(s_ext["symbol"].unique())
    to_fetch_y = [s for s in new_syms if s not in SYNTHETIC_OR_NON_US_STOCK]
    print(f"  [PIT-Yahoo60m] Pulling 2-Yr 60m Yahoo bars for {len(to_fetch_y)} SEC-listed PIT stocks...", flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        y_raw_new = list(ex.map(lambda s: _fetch_yahoo_60m_730d(s.replace("USDT", ""), s, NEW_PIT_SECTOR_MAP.get(s, "Other")), to_fetch_y))

    sec_peer_1h = s_ext.groupby(["ext_avail_ms", "sector"], observed=True)["ext_raw_r4"].mean().reset_index().rename(columns={"ext_raw_r4": "_sec_r4"})
    cs_med_1h = s_ext.groupby("ext_avail_ms")[["ext_r4_atr", "ext_vwap_z6", "ext_vwap_z18"]].agg(["median", "std"])
    cs_med_1h.columns = [f"_{a}_{b}" for a, b in cs_med_1h.columns]
    cs_med_1h = cs_med_1h.reset_index()

    y_scored_parts = []
    yahoo_spot_ok = set()
    for d in y_raw_new:
        if d is None or len(d) < 120:
            continue
        sym_lbl = d["symbol"].iloc[0]
        yahoo_spot_ok.add(sym_lbl)
        d = d.sort_values("ext_open_ms").reset_index(drop=True).copy()
        c, h, l, v = d["c"], d["h"], d["l"], d["v"]
        prev_c = c.shift(1)
        tr = pd.concat([h - l, (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
        atr1h = (tr.ewm(span=14, adjust=False, min_periods=10).mean() / (c + EPS)).clip(lower=1e-4)
        d["ext_atr1h"] = atr1h.astype("float32")
        d["ext_raw_r4"] = c.pct_change(4).fillna(0.0).astype("float32")
        for k in (1, 2, 4, 7, 14):
            d[f"ext_r{k}_atr"] = (c.pct_change(k) / (atr1h + EPS)).clip(-10, 10).astype("float32")
        tp_v = ((h + l + c) / 3.0) * (v + 1.0)
        for win in (6, 18):
            vw = tp_v.rolling(win, min_periods=3).sum() / ((v + 1.0).rolling(win, min_periods=3).sum() + EPS)
            d[f"ext_vwap_z{win}"] = ((c - vw) / (c * atr1h + EPS)).clip(-10, 10).astype("float32")
            hh = h.rolling(win, min_periods=3).max()
            ll = l.rolling(win, min_periods=3).min()
            d[f"ext_rng_{win}"] = ((c - ll) / (hh - ll + EPS)).astype("float32")
        diff = c.diff(1)
        up = diff.clip(lower=0.0).ewm(span=8, adjust=False).mean()
        dn = (-diff.clip(upper=0.0)).ewm(span=8, adjust=False).mean()
        d["ext_rsi8"] = ((up - dn) / (up + dn + EPS)).astype("float32")
        d["ext_rvol14"] = (v / (v.rolling(28, min_periods=7).median() + 1.0)).clip(0, 15).astype("float32")

        d = d.merge(sec_peer_1h, on=["ext_avail_ms", "sector"], how="left")
        d["ext_rel_sec_r4"] = ((d["ext_raw_r4"] - d["_sec_r4"].fillna(0.0)) / (d["ext_atr1h"] + EPS)).clip(-10, 10).astype("float32")
        d = d.merge(cs_med_1h, on="ext_avail_ms", how="left")
        for col_src, col_rk in [("ext_r4_atr", "ext_cs_rank_r4"), ("ext_vwap_z6", "ext_cs_rank_vwap6"), ("ext_vwap_z18", "ext_cs_rank_vwap18")]:
            z_approx = (d[col_src] - d[f"_{col_src}_median"].fillna(0.0)) / (d[f"_{col_src}_std"].fillna(1.0) + 0.1)
            d[col_rk] = np.clip(0.25 * np.tanh(z_approx * 0.7), -0.48, 0.48).astype("float32")

        d = pd.merge_asof(d.sort_values("ext_avail_ms"), m_ext.sort_values("ext_avail_ms"), on="ext_avail_ms", direction="backward")
        for mc in ["macro_vix_z18", "macro_vix_r1_z", "macro_ndx_r1_atr", "macro_ndx_r4", "macro_smh_vs_ndx_r4", "macro_igv_vs_ndx_r4", "macro_iwm_vs_ndx_r4", "macro_tnx_r4"]:
            d[mc] = d[mc].fillna(0.0).astype("float32")
        d["ext_rel_ndx_r4"] = ((d["ext_raw_r4"] - d["macro_ndx_r4"]) / (d["ext_atr1h"] + EPS)).clip(-10, 10).astype("float32")

        Xd = np.nan_to_num(d[TEACHER_V3_COLS].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
        d["ext_teacher_v3_cs_z"] = (0.65 * t_lgb.predict(Xd) + 0.35 * np.clip(t_ridge.predict(Xd), -1.9, 1.9)).astype("float32")
        y_scored_parts.append(d[["ext_avail_ms", "symbol", "ext_teacher_v3_cs_z", "ext_vwap_z18", "ext_rel_sec_r4"]].rename(columns={
            "ext_vwap_z18": "ext_vwap_z18_v3",
            "ext_rel_sec_r4": "ext_rel_sec_r4_v3",
        }))

    if y_scored_parts:
        ext_align_new = pd.concat(y_scored_parts, ignore_index=True).drop_duplicates(subset=["ext_avail_ms", "symbol"]).sort_values("ext_avail_ms")
        new_df = pd.merge_asof(
            new_df.sort_values("bar_close_ms"),
            ext_align_new,
            left_on="bar_close_ms",
            right_on="ext_avail_ms",
            by="symbol",
            direction="backward",
            tolerance=np.int64(18 * 3600 * 1000),
        ).drop(columns=["ext_avail_ms"])
    else:
        for c in ("ext_teacher_v3_cs_z", "ext_vwap_z18_v3", "ext_rel_sec_r4_v3"):
            new_df[c] = np.float32(0.0)

    macro_align = m_ext[[
        "ext_avail_ms", "macro_vix_z18", "macro_vix_r1_z",
        "macro_ndx_r1_atr", "macro_smh_vs_ndx_r4", "macro_iwm_vs_ndx_r4",
    ]].drop_duplicates(subset=["ext_avail_ms"]).sort_values("ext_avail_ms")
    new_df = pd.merge_asof(
        new_df.sort_values("bar_close_ms"),
        macro_align,
        left_on="bar_close_ms",
        right_on="ext_avail_ms",
        direction="backward",
        tolerance=np.int64(24 * 3600 * 1000),
    ).drop(columns=["bar_close_ms", "ext_avail_ms"])

    for c in ["ext_teacher_v3_cs_z", "ext_vwap_z18_v3", "ext_rel_sec_r4_v3", "macro_vix_z18", "macro_vix_r1_z", "macro_ndx_r1_atr", "macro_smh_vs_ndx_r4", "macro_iwm_vs_ndx_r4"]:
        new_df[c] = new_df[c].fillna(0.0).astype("float32")
    new_df["has_yahoo_spot"] = new_df["symbol"].isin(yahoo_spot_ok)

    # 5) Cross-Sectional Ranks across the combined active equity universe at each 5m timestamp
    ref_cols_cs = ["open_time", "symbol", "ret_12_watr", "vwap_stretch_4h", "ofi_6", "ob_imb_10", "ob_imb_10_ema6", "oi_chg_1h", "prem_zscore_6h", "smart_vs_retail_ls"]
    comb_cs = pd.concat([
        core_eq[[c for c in ref_cols_cs if c in core_eq.columns]].assign(_is_new=False),
        new_df[[c for c in ref_cols_cs if c in new_df.columns]].assign(_is_new=True),
    ], ignore_index=True)
    cg = comb_cs.groupby("open_time", observed=True)
    comb_cs["cs_rank_ret_12"] = cg["ret_12_watr"].rank(pct=True).fillna(0.5).astype("float32")
    comb_cs["cs_rank_vwap_stretch_4h"] = cg["vwap_stretch_4h"].rank(pct=True).fillna(0.5).astype("float32")
    comb_cs["cs_rank_ofi_6"] = cg["ofi_6"].rank(pct=True).fillna(0.5).astype("float32")
    comb_cs["cs_rank_ob_imb_10"] = (cg["ob_imb_10"].rank(pct=True).fillna(0.5) - 0.5).astype("float32")
    comb_cs["cs_rank_oi_chg_1h"] = cg["oi_chg_1h"].rank(pct=True).fillna(0.5).astype("float32")
    comb_cs["cs_rank_prem_z"] = cg["prem_zscore_6h"].rank(pct=True).fillna(0.5).astype("float32")
    comb_cs["cs_rank_smart_vs_retail"] = cg["smart_vs_retail_ls"].rank(pct=True).fillna(0.5).astype("float32")

    rk_cols = ["cs_rank_ret_12", "cs_rank_vwap_stretch_4h", "cs_rank_ofi_6", "cs_rank_ob_imb_10", "cs_rank_oi_chg_1h", "cs_rank_prem_z", "cs_rank_smart_vs_retail"]
    new_rks = comb_cs.loc[comb_cs["_is_new"], ["open_time", "symbol"] + rk_cols]
    new_df = new_df.drop(columns=[c for c in rk_cols if c in new_df.columns]).merge(new_rks, on=["open_time", "symbol"], how="left")

    for col in EQUITY_HYBRID_V3_FEATURES:
        if col != "sector_id":
            new_df[col] = new_df[col].replace([np.inf, -np.inf], np.nan).fillna(0.0).astype("float32")

    # 6) Exact 72-bar Chandelier Trailing Labels (`t+1` OPEN execution, `0.15%` round-trip cost)
    out_lbl = []
    core_med_wave = core_eq.groupby("open_time")["raw_wave_ret"].median().rename("_core_med_wave")
    for _, sub in new_df.groupby("symbol", sort=False):
        sub = sub.sort_values("open_time").reset_index(drop=True).copy()
        o = sub["open"].values.astype("float64")
        h = sub["high"].values.astype("float64")
        l = sub["low"].values.astype("float64")
        c = sub["close"].values.astype("float64")
        watr = sub["wave_atr_pct"].values.astype("float64")
        min_watr = cfg.min_atr_equity

        atr_eff = np.clip(watr, min_watr, 0.022)
        sub["sl_pct_plan"] = np.clip(cfg.sl_atr_mult * atr_eff, 0.0065, cfg.max_stop_pct).astype("float32")
        sub["act_pct_plan"] = np.maximum(cfg.trail_activate_atr_mult * atr_eff, 0.0072).astype("float32")
        sub["trail_pct_plan"] = (cfg.trail_giveback_atr_mult * atr_eff).astype("float32")

        n = len(c)
        m = max(0, n - MAX_HOLD_BARS_5M - 1)
        raw_wave = np.full(n, np.nan, dtype="float32")
        if m > 0:
            ep = np.where(o[1:m + 1] > 0, o[1:m + 1], 1.0)
            w_blend = (
                0.22 * (c[6:m + 6] - ep) / ep
                + 0.23 * (c[12:m + 12] - ep) / ep
                + 0.32 * (c[36:m + 36] - ep) / ep
                + 0.23 * (c[72:m + 72] - ep) / ep
            )
            raw_wave[:m] = np.where(o[1:m + 1] > 0, w_blend, np.nan).astype("float32")
        sub["raw_wave_ret"] = raw_wave

        yl, rl = _simulate_vectorized_5m_trailing(o, h, l, c, watr, +1, min_watr, cfg)
        ys, rs = _simulate_vectorized_5m_trailing(o, h, l, c, watr, -1, min_watr, cfg)
        sub["y_long"], sub["net_ret_long"] = yl, rl
        sub["y_short"], sub["net_ret_short"] = ys, rs
        out_lbl.append(sub)

    new_df = pd.concat(out_lbl, ignore_index=True).sort_values(["open_time", "symbol"]).reset_index(drop=True)
    new_df = new_df.merge(core_med_wave, on="open_time", how="left")
    watr_denom = np.clip(new_df["wave_atr_pct"].values, 0.0032, 0.0300)
    new_df["cs_excess_z"] = np.clip((new_df["raw_wave_ret"] - new_df["_core_med_wave"].fillna(0.0)) / watr_denom, -5.0, 5.0).astype("float32")
    new_df["raw_wave_z"] = np.clip(new_df["raw_wave_ret"] / watr_denom, -5.0, 5.0).astype("float32")
    new_df = new_df.drop(columns=["_core_med_wave"])

    ny_t = pd.to_datetime(new_df["open_time"], unit="ms", utc=True).dt.tz_convert("America/New_York")
    ny_m = (ny_t.dt.hour * 60 + ny_t.dt.minute).values
    is_w = (ny_t.dt.dayofweek < 5).values
    new_df["is_tradable_event"] = (
        is_w & (ny_m >= 420) & (ny_m < 940)
        & (new_df["wave_atr_pct"].values >= 0.0028)
        & (new_df["vol_regime_24h"].values <= 2.65)
    )

    new_df.to_parquet(cache_p, index=False)
    print(f"  [PIT-New30 Panel] Saved {new_df.shape} across {new_df['symbol'].nunique()} new PIT equities in {time.time()-t0:.1f}s!", flush=True)
    return new_df


def score_new30_with_core_trained_v5_specialists(
    core_panel: pd.DataFrame,
    new_panel: pd.DataFrame,
    cfg: QuantConfig,
    train_on_all_57: bool = False,
) -> Tuple[pd.DataFrame, Optional[dict]]:
    """
    Zero-Leakage Walk-Forward Scoring of the 30 New PIT-Liquid US Equities:
      - If `train_on_all_57=False` (Core-Preserved Architecture): fits Specialists E, F, G4, G5
        strictly on the clean core US Equities (`< tr_end_cutoff`, calibrated on `cal_m`),
        then scores the 30 new PIT equities in each blind OOS test window `[t_test_start, t_test_end)`.
      - If `train_on_all_57=True` (Naïve Full-57 Retrain): trains & calibrates on ALL 57 US Equities
        together, returning full 60-symbol scored grid + new fold logs to test tree-split dilution!
    """
    tag = "all57_retrain" if train_on_all_57 else "core27_trained_new30_oos"
    cache_s = PIT_DIR / f"scored_pit_{tag}.parquet"
    cache_m = PIT_DIR / f"meta_pit_{tag}.json"
    if cache_s.exists() and (not train_on_all_57 or cache_m.exists()):
        print(f"  [WF-Score {tag}] Loaded cached scores.", flush=True)
        m_out = json.loads(cache_m.read_text(encoding="utf-8")) if train_on_all_57 else None
        return pd.read_parquet(cache_s), m_out

    t0 = time.time()
    common_cols = sorted(list(set(core_panel.columns).intersection(set(new_panel.columns))))
    core_eq = core_panel[core_panel["asset_class"] == "US_Equity"][common_cols].assign(_is_core=True)
    new_eq = new_panel[common_cols].assign(_is_core=False)
    df = pd.concat([core_eq, new_eq], ignore_index=True).sort_values(["open_time", "symbol"]).reset_index(drop=True)

    day_ms = 24 * 3600 * 1000
    embargo_ms = EMBARGO_BARS_5M * 5 * 60 * 1000
    jul15_ms = int(pd.Timestamp("2026-07-15", tz="UTC").timestamp() * 1000)

    ny_dt = pd.to_datetime(df["open_time"], unit="ms", utc=True).dt.tz_convert("America/New_York")
    ny_mins = (ny_dt.dt.hour * 60 + ny_dt.dt.minute).values
    is_wkday = (ny_dt.dt.dayofweek < 5).values
    watr_all = df["wave_atr_pct"].values.astype("float64")
    vol_reg_all = df["vol_regime_24h"].values.astype("float64")
    is_core_arr = df["_is_core"].values

    trad_rev = is_wkday & (ny_mins >= 420) & (ny_mins < 940) & (watr_all >= 0.0028) & (vol_reg_all <= 2.65)
    trad_brk = is_wkday & (ny_mins >= 420) & (ny_mins < 930) & (watr_all >= 0.0028) & (vol_reg_all <= 2.75)
    rng4 = df["range_pos_4h"].values
    ret3 = df["ret_3_watr"].values
    rvol = np.maximum(df["rvol_2h"].values, df["tod_rvol_7d"].values)
    ofi3 = df["ofi_3"].values
    long_brk_cand = trad_brk & (rng4 >= 0.76) & (ret3 >= 0.25) & (rvol >= 1.10) & (ofi3 > -0.10)
    short_brk_cand = trad_brk & (rng4 <= 0.24) & (ret3 <= -0.25) & (rvol >= 1.10) & (ofi3 < 0.10)

    rl_all = df["net_ret_long"].values
    rs_all = df["net_ret_short"].values
    watr_denom = np.clip(watr_all, 0.0030, 0.0350)

    # Cross-sectional median strictly on training pool to avoid any distribution shift
    fit_pool_mask = np.ones(len(df), dtype=bool) if train_on_all_57 else is_core_arr
    med_map_l = df.loc[fit_pool_mask].groupby("open_time")["net_ret_long"].median()
    med_map_s = df.loc[fit_pool_mask].groupby("open_time")["net_ret_short"].median()
    med_rl = df["open_time"].map(med_map_l).fillna(0.0).values
    med_rs = df["open_time"].map(med_map_s).fillna(0.0).values
    cs_rl_all = rl_all - med_rl
    cs_rs_all = rs_all - med_rs

    path_z_long = np.clip(rl_all, -0.045, 0.09).astype("float32")
    path_z_short = np.clip((0.72 * cs_rs_all + 0.28 * rs_all) / watr_denom, -4.5, 4.5).astype("float32")
    yl_win_rev = (rl_all > 0.0010).astype("float32")
    ys_win_rev = (rs_all > 0.0006).astype("float32")
    wave_target = df["cs_excess_z"].values.astype("float32")

    y_rz_long_brk = np.clip(rl_all / watr_denom, -4.5, 5.5).astype("float32")
    y_rz_short_brk = np.clip(rs_all / watr_denom, -4.5, 5.5).astype("float32")
    yl_win_brk = (rl_all > 0.0010).astype("float32")
    ys_win_brk = (rs_all > 0.0010).astype("float32")

    open_times = df["open_time"].values
    sym_all = df["symbol"].values
    pre_jul = (open_times < jul15_ms)

    X_hyb_rd = np.nan_to_num(df[EQUITY_HYBRID_V3_FEATURES].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    X_hyb_lgb = X_hyb_rd.copy()
    for j, col in enumerate(EQUITY_HYBRID_V3_FEATURES):
        if col in OB_DEPTH_MASK_COLS:
            X_hyb_lgb[pre_jul, j] = np.nan

    X_brk = np.nan_to_num(df[EQUITY_TREND_G_FEATURES].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    for j, col in enumerate(EQUITY_TREND_G_FEATURES):
        if col in OB_DEPTH_MASK_COLS:
            X_brk[pre_jul, j] = np.nan

    out_cols = [
        "ze_l", "pe_l", "ee_l", "ze_s", "pe_s", "ee_s",
        "zf_l", "pf_l", "ef_l", "zf_s", "pf_s", "ef_s",
        "zg_l", "pg_l", "eg_l", "zg_s", "pg_s", "eg_s",
        "zg5_l", "pg5_l", "eg5_l", "zg5_s", "pg5_s", "eg5_s",
    ]
    buf = {c: np.full(len(df), np.nan, dtype="float32") for c in out_cols}
    logs_out = {"E": [], "F": [], "G4": [], "G5": []}

    first_test_start = int(pd.Timestamp("2026-09-27", tz="UTC").timestamp() * 1000)
    max_ts = int(open_times.max())
    step_ms = cfg.retrain_step_days * day_ms
    cal_ms = 18 * day_ms
    valid_rev = (~np.isnan(rl_all)) & (~np.isnan(rs_all)) & (~np.isnan(wave_target))
    valid_brk = (~np.isnan(rl_all)) & (~np.isnan(rs_all))

    fold_idx = 0
    t_test_start = first_test_start
    while t_test_start < max_ts:
        t_test_end = min(t_test_start + step_ms, max_ts + 1)
        t_cal_start = t_test_start - cal_ms
        in_test = (open_times >= t_test_start) & (open_times < t_test_end)
        tr_end_cutoff = t_cal_start - embargo_ms
        score_target_mask = in_test if train_on_all_57 else (in_test & (~is_core_arr))

        # 1) Specialists E (tau=None) & F (tau=48.0)
        base_rev = fit_pool_mask & trad_rev & valid_rev
        tr_m = base_rev & (open_times < tr_end_cutoff)
        cal_m = base_rev & (open_times >= t_cal_start) & (open_times < (t_test_start - embargo_ms))
        te_rev = trad_rev & score_target_mask

        if te_rev.sum() > 0 and tr_m.sum() >= 1200 and cal_m.sum() >= 160:
            for sp_key, pref, tau in [("E", "e", None), ("F", "f", 48.0)]:
                if tau is not None:
                    age_d = np.maximum(0.0, (tr_end_cutoff - open_times[tr_m]) / float(day_ms))
                    sw_tr = np.exp(-age_d / float(tau)).astype("float32")
                else:
                    sw_tr = None

                Xl_tr, Xr_tr = X_hyb_lgb[tr_m], X_hyb_rd[tr_m]
                wv_tr = wave_target[tr_m]
                cut_es = int(len(Xl_tr) * 0.85)
                gap_es = min(1200, int(len(Xl_tr) * 0.03))
                wave_reg = lgb.LGBMRegressor(
                    n_estimators=260, learning_rate=0.025, num_leaves=14, max_depth=4,
                    min_child_samples=260, colsample_bytree=0.66, subsample=0.76, subsample_freq=1,
                    reg_alpha=5.0, reg_lambda=15.0, objective="huber", alpha=1.15,
                    random_state=42, n_jobs=-1, verbose=-1,
                )
                if len(Xl_tr[cut_es + gap_es:]) >= 240:
                    es_kw = {"eval_sample_weight": [sw_tr[cut_es + gap_es:]]} if sw_tr is not None else {}
                    wave_reg.fit(
                        Xl_tr[:cut_es], wv_tr[:cut_es],
                        sample_weight=sw_tr[:cut_es] if sw_tr is not None else None,
                        eval_set=[(Xl_tr[cut_es + gap_es:], wv_tr[cut_es + gap_es:])],
                        callbacks=[lgb.early_stopping(25, verbose=False)],
                        **es_kw,
                    )
                else:
                    wave_reg.fit(Xl_tr, wv_tr, sample_weight=sw_tr)

                ridge_cs = make_pipeline(RobustScaler(), Ridge(alpha=6500.0))
                ridge_cs.fit(Xr_tr, wv_tr)

                l_mod = _fit_pure_side(
                    Xl_tr, Xr_tr, sw_tr, yl_win_rev[tr_m], path_z_long[tr_m],
                    X_hyb_lgb[cal_m], X_hyb_rd[cal_m], watr_all[cal_m], sym_all[cal_m],
                    rl_all[cal_m], cs_rl_all[cal_m], path_z_long[cal_m],
                    wave_reg, ridge_cs, +1.0, True,
                )
                s_mod = _fit_pure_side(
                    Xl_tr, Xr_tr, sw_tr, ys_win_rev[tr_m], path_z_short[tr_m],
                    X_hyb_lgb[cal_m], X_hyb_rd[cal_m], watr_all[cal_m], sym_all[cal_m],
                    rs_all[cal_m], cs_rs_all[cal_m], path_z_short[cal_m],
                    wave_reg, ridge_cs, -1.0, True,
                )
                zl, pl, el = l_mod.score(X_hyb_lgb[te_rev], X_hyb_rd[te_rev], watr_all[te_rev], sym_all[te_rev], +1.0, True)
                zs, ps, es = s_mod.score(X_hyb_lgb[te_rev], X_hyb_rd[te_rev], watr_all[te_rev], sym_all[te_rev], -1.0, True)
                buf[f"z{pref}_l"][te_rev], buf[f"p{pref}_l"][te_rev], buf[f"e{pref}_l"][te_rev] = zl, pl, el
                buf[f"z{pref}_s"][te_rev], buf[f"p{pref}_s"][te_rev], buf[f"e{pref}_s"][te_rev] = zs, ps, es

                logs_out[sp_key].append({
                    "fold": fold_idx, "assetClass": "US_Equity",
                    "testStart": pd.to_datetime(t_test_start, unit="ms", utc=True).strftime("%Y-%m-%d"),
                    "testEnd": pd.to_datetime(t_test_end - 1, unit="ms", utc=True).strftime("%Y-%m-%d"),
                    "longValIC": round(l_mod.val_ic, 4), "longValBps": round(l_mod.val_tail_bps, 1),
                    "longGate": round(l_mod.gate_weight, 2),
                    "shortValIC": round(s_mod.val_ic, 4), "shortValBps": round(s_mod.val_tail_bps, 1),
                    "shortGate": round(s_mod.gate_weight, 2),
                })

        # 2) Specialists G4 (LGBM Trend Breakout) & G5 (Dual-Family LGBM+CatBoost Trend Breakout)
        tr_l_b = fit_pool_mask & long_brk_cand & valid_brk & (open_times < tr_end_cutoff)
        cal_l_b = fit_pool_mask & long_brk_cand & valid_brk & (open_times >= t_cal_start) & (open_times < (t_test_start - embargo_ms))
        te_l_b = long_brk_cand & score_target_mask

        tr_s_b = fit_pool_mask & short_brk_cand & valid_brk & (open_times < tr_end_cutoff)
        cal_s_b = fit_pool_mask & short_brk_cand & valid_brk & (open_times >= t_cal_start) & (open_times < (t_test_start - embargo_ms))
        te_s_b = short_brk_cand & score_target_mask

        g4_rec = {
            "fold": fold_idx, "assetClass": "US_Equity",
            "testStart": pd.to_datetime(t_test_start, unit="ms", utc=True).strftime("%Y-%m-%d"),
            "testEnd": pd.to_datetime(t_test_end - 1, unit="ms", utc=True).strftime("%Y-%m-%d"),
            "longValIC": 0.0, "longGate": 0.0, "shortValIC": 0.0, "shortGate": 0.0,
        }
        g5_rec = dict(g4_rec)

        if te_l_b.sum() > 0 and tr_l_b.sum() >= 600 and cal_l_b.sum() >= 60:
            sw_l = np.exp(-np.maximum(0.0, (tr_end_cutoff - open_times[tr_l_b]) / float(day_ms)) / 52.0).astype("float32")
            m_g4_l = _fit_trend_side(X_brk[tr_l_b], sw_l, yl_win_brk[tr_l_b], y_rz_long_brk[tr_l_b], X_brk[cal_l_b], watr_all[cal_l_b], sym_all[cal_l_b], rl_all[cal_l_b], y_rz_long_brk[cal_l_b], True, 101 + fold_idx)
            zl4, pl4, el4 = m_g4_l.score(X_brk[te_l_b], watr_all[te_l_b], sym_all[te_l_b], True)
            buf["zg_l"][te_l_b], buf["pg_l"][te_l_b], buf["eg_l"][te_l_b] = zl4, pl4, el4
            g4_rec["longValIC"], g4_rec["longGate"] = round(m_g4_l.val_ic, 4), round(m_g4_l.gate_weight, 2)

            m_g5_l = _fit_dual_family_trend_side_v5(X_brk[tr_l_b], sw_l, yl_win_brk[tr_l_b], y_rz_long_brk[tr_l_b], X_brk[cal_l_b], watr_all[cal_l_b], sym_all[cal_l_b], rl_all[cal_l_b], y_rz_long_brk[cal_l_b], True, 201 + fold_idx)
            zl5, pl5, el5 = m_g5_l.score(X_brk[te_l_b], watr_all[te_l_b], sym_all[te_l_b], True)
            buf["zg5_l"][te_l_b], buf["pg5_l"][te_l_b], buf["eg5_l"][te_l_b] = zl5, pl5, el5
            g5_rec["longValIC"], g5_rec["longGate"] = round(m_g5_l.val_ic, 4), round(m_g5_l.gate_weight, 2)

        if te_s_b.sum() > 0 and tr_s_b.sum() >= 600 and cal_s_b.sum() >= 60:
            sw_s = np.exp(-np.maximum(0.0, (tr_end_cutoff - open_times[tr_s_b]) / float(day_ms)) / 52.0).astype("float32")
            m_g4_s = _fit_trend_side(X_brk[tr_s_b], sw_s, ys_win_brk[tr_s_b], y_rz_short_brk[tr_s_b], X_brk[cal_s_b], watr_all[cal_s_b], sym_all[cal_s_b], rs_all[cal_s_b], y_rz_short_brk[cal_s_b], True, 301 + fold_idx)
            zs4, ps4, es4 = m_g4_s.score(X_brk[te_s_b], watr_all[te_s_b], sym_all[te_s_b], True)
            buf["zg_s"][te_s_b], buf["pg_s"][te_s_b], buf["eg_s"][te_s_b] = zs4, ps4, es4
            g4_rec["shortValIC"], g4_rec["shortGate"] = round(m_g4_s.val_ic, 4), round(m_g4_s.gate_weight, 2)

            m_g5_s = _fit_dual_family_trend_side_v5(X_brk[tr_s_b], sw_s, ys_win_brk[tr_s_b], y_rz_short_brk[tr_s_b], X_brk[cal_s_b], watr_all[cal_s_b], sym_all[cal_s_b], rs_all[cal_s_b], y_rz_short_brk[cal_s_b], True, 401 + fold_idx)
            zs5, ps5, es5 = m_g5_s.score(X_brk[te_s_b], watr_all[te_s_b], sym_all[te_s_b], True)
            buf["zg5_s"][te_s_b], buf["pg5_s"][te_s_b], buf["eg5_s"][te_s_b] = zs5, ps5, es5
            g5_rec["shortValIC"], g5_rec["shortGate"] = round(m_g5_s.val_ic, 4), round(m_g5_s.gate_weight, 2)

        logs_out["G4"].append(g4_rec)
        logs_out["G5"].append(g5_rec)
        print(f"  [WF-Score {tag}] Fold {fold_idx} ({g4_rec['testStart']}..{g4_rec['testEnd']}) scored in {time.time()-t0:.1f}s", flush=True)
        fold_idx += 1
        t_test_start = t_test_end

    keep_mask = np.ones(len(df), dtype=bool) if train_on_all_57 else (~is_core_arr)
    keep_mask &= (open_times >= first_test_start)
    base_keep = [
        "open_time", "symbol", "asset_class", "sector",
        "open", "high", "low", "close",
        "is_tradable_event", "wave_atr_pct", "sl_pct_plan", "act_pct_plan", "trail_pct_plan",
        "ofi_3", "m1_last1_ofi", "m1_ofi_rev", "macro_vix_z18",
    ]
    for opt_c in ("ob_depth_10_usd", "has_yahoo_spot"):
        if opt_c in df.columns:
            base_keep.append(opt_c)

    sub_out = df.loc[keep_mask, base_keep].copy()
    for c in out_cols:
        sub_out[c] = buf[c][keep_mask]
    # Fill Specialists A, B, C, D, H as NaN on new non-core symbols
    for c_na in [
        "za_l", "pa_l", "ea_l", "za_s", "pa_s", "ea_s",
        "zb_l", "pb_l", "eb_l", "zb_s", "pb_s", "eb_s",
        "zc_l", "pc_l", "ec_l", "zc_s", "pc_s", "ec_s",
        "zd_l", "pd_l", "ed_l", "zd_s", "pd_s", "ed_s",
        "zh_l", "ph_l", "eh_l", "zh_s", "ph_s", "eh_s",
    ]:
        sub_out[c_na] = np.float32(np.nan)

    sub_out.to_parquet(cache_s, index=False)
    if train_on_all_57:
        cache_m.write_text(json.dumps(logs_out, indent=2), encoding="utf-8")
        return sub_out, logs_out
    return sub_out, None


def apply_causal_pit_mask(
    grid: pd.DataFrame,
    pit_1d: pd.DataFrame,
    min_3d_vol_usd: float,
    min_age_days: int = 7,
    min_book_depth_usd: float = 0.0,
    require_yahoo_spot_on_new: bool = False,
    protect_core27: bool = False,
    core27_syms: Optional[set] = None,
) -> pd.DataFrame:
    """
    Applies 100% Causal Point-in-Time Universe Masking:
      - `pit_prev3d_qvol` on date `D` uses ONLY completed days `<= D-1` (zero future lookahead!).
      - IMPORTANT: Masking ONLY disables NEW entries (`is_tradable_event = False` and NaNs entry z-scores)
        while KEEPING OHLC price rows intact so any already-open position can ALWAYS close cleanly!
    """
    df = grid.copy()
    df["date"] = pd.to_datetime(df["open_time"], unit="ms", utc=True).dt.strftime("%Y-%m-%d")
    pit_lut = pit_1d[["symbol", "date", "pit_prev3d_qvol", "pit_age_days"]].drop_duplicates(subset=["symbol", "date"])
    df = df.merge(pit_lut, on=["symbol", "date"], how="left")

    is_eq = (df["asset_class"] == "US_Equity").values
    pit_ok = (df["pit_prev3d_qvol"].fillna(0.0).values >= min_3d_vol_usd) & (df["pit_age_days"].fillna(0).values >= min_age_days)

    if min_book_depth_usd > 0.0 and "ob_depth_10_usd" in df.columns:
        pit_ok &= (df["ob_depth_10_usd"].fillna(0.0).values >= min_book_depth_usd)

    if require_yahoo_spot_on_new and "has_yahoo_spot" in df.columns:
        pit_ok &= df["has_yahoo_spot"].fillna(True).values.astype(bool)

    if protect_core27 and core27_syms is not None:
        is_core = df["symbol"].isin(core27_syms).values
        pit_ok = is_core | pit_ok

    block = is_eq & (~pit_ok)
    df.loc[block, "is_tradable_event"] = False
    for zc in ("zg_l", "zg_s", "zg5_l", "zg5_s"):
        if zc in df.columns:
            df.loc[block, zc] = np.nan
    return df.drop(columns=["date", "pit_prev3d_qvol", "pit_age_days"])


def main():
    t0 = time.time()
    cfg = QuantConfig()
    v3_dir = cfg.data_dir / "pure_binance_v3"

    # Wait if task-947 is finishing the last few symbols
    meta_clean = json.loads((PIT_DIR / "clean_new_pit_symbols.json").read_text(encoding="utf-8"))
    expected = meta_clean["clean_new_symbols"]
    while True:
        ready = sum(1 for s in expected if (PIT_DIR / f"{s}_5m_mardec.parquet").exists() and (PIT_DIR / f"{s}_1m_micro5m.parquet").exists())
        if ready >= len(expected):
            time.sleep(3.0)
            break
        print(f"  Waiting for PIT 5m+1m download ({ready}/{len(expected)} ready)...", flush=True)
        time.sleep(5.0)

    pit_1d = pd.read_parquet(SCRATCH / "all_216_equities_1d_pit.parquet")
    core_panel = pd.read_parquet(v3_dir / "labeled_panel_v3_hybrid_52yahoo_1m_depth30.parquet")
    new30_panel = build_new30_labeled_hybrid_panel(cfg)

    # Load exact V5 30-symbol grid & meta logs
    grid_v5_core, meta_v5 = build_full_8spec_v5_grid(cfg)
    core_eq_syms = set(grid_v5_core.loc[grid_v5_core["asset_class"] == "US_Equity", "symbol"].unique())
    # Attach ob_depth_10_usd & has_yahoo_spot=True to grid_v5_core
    sep27_ms = int(pd.Timestamp("2026-09-27", tz="UTC").timestamp() * 1000)
    if "ob_depth_10_usd" in core_panel.columns:
        core_dep = core_panel.loc[core_panel["open_time"] >= sep27_ms, ["open_time", "symbol", "ob_depth_10_usd"]].drop_duplicates(subset=["open_time", "symbol"])
    else:
        dep_parts = []
        for sym in core_eq_syms:
            p_raw = cfg.data_dir / f"{sym}_5m_v3_mardec.parquet"
            if p_raw.exists():
                ds = pd.read_parquet(p_raw, columns=["open_time", "ob_depth_10_usd"])
                ds = ds[ds["open_time"] >= sep27_ms].copy()
                ds["symbol"] = sym
                dep_parts.append(ds)
        d6 = pd.read_parquet(v3_dir / "new6_bookdepth_jul_dec.parquet", columns=["open_time", "symbol", "ob_depth_10_usd"])
        dep_parts.append(d6[d6["open_time"] >= sep27_ms])
        core_dep = pd.concat(dep_parts, ignore_index=True).dropna(subset=["ob_depth_10_usd"]).drop_duplicates(subset=["open_time", "symbol"])
    grid_v5_core = grid_v5_core.merge(core_dep, on=["open_time", "symbol"], how="left")
    grid_v5_core["has_yahoo_spot"] = True

    # 1) Score new 30 PIT equities using Core-Trained V5 Specialists (zero split dilution!)
    scored_new30, _ = score_new30_with_core_trained_v5_specialists(core_panel, new30_panel, cfg, train_on_all_57=False)
    common_grid_cols = [c for c in grid_v5_core.columns if c in scored_new30.columns]
    grid_60_core_preserved = pd.concat([
        grid_v5_core[common_grid_cols],
        scored_new30[common_grid_cols],
    ], ignore_index=True).sort_values(["open_time", "symbol"]).reset_index(drop=True)

    # 2) Also test Naïve Full-57 Retrain (mixing all 30 new heterogeneous symbols into tree training!)
    scored_all57, logs_all57 = score_new30_with_core_trained_v5_specialists(core_panel, new30_panel, cfg, train_on_all_57=True)
    # Merge core A..D scores onto core symbols in scored_all57 so A..D still work where available
    ad_cols = ["open_time", "symbol", "za_l", "pa_l", "ea_l", "za_s", "pa_s", "ea_s", "zb_l", "pb_l", "eb_l", "zb_s", "pb_s", "eb_s", "zc_l", "pc_l", "ec_l", "zc_s", "pc_s", "ec_s", "zd_l", "pd_l", "ed_l", "zd_s", "pd_s", "ed_s"]
    scored_all57_clean = scored_all57.drop(columns=[c for c in ad_cols[2:] if c in scored_all57.columns]).merge(
        grid_v5_core[ad_cols], on=["open_time", "symbol"], how="left"
    ).sort_values(["open_time", "symbol"]).reset_index(drop=True)
    meta_all57 = dict(meta_v5)
    meta_all57["specialistE_52TickerMacro_1m_Depth30"] = logs_all57["E"]
    meta_all57["specialistF_Decay_52TickerMacro_1m_Depth30"] = logs_all57["F"]
    meta_all57["specialistG_TrendBreakout"] = logs_all57["G4"]
    meta_all57["specialistG5_DualFamilyTrend"] = logs_all57["G5"]

    experiments = [
        ("0A_V5_Static_30Sym_MultiAsset", grid_v5_core, meta_v5, "ALL"),
        ("0B_V5_Static_27US_Equities_Only", grid_v5_core, meta_v5, "US_EQUITY_ONLY"),
        (
            "1A_All216_PIT_15M_Loose_AllNewInclSynthetic",
            apply_causal_pit_mask(grid_60_core_preserved, pit_1d, min_3d_vol_usd=15e6, min_age_days=5, min_book_depth_usd=0.0, require_yahoo_spot_on_new=False),
            meta_v5, "US_EQUITY_ONLY",
        ),
        (
            "1B_All216_PIT_15M_Naive57Retrain",
            apply_causal_pit_mask(scored_all57_clean, pit_1d, min_3d_vol_usd=15e6, min_age_days=5, min_book_depth_usd=0.0, require_yahoo_spot_on_new=False),
            meta_all57, "US_EQUITY_ONLY",
        ),
        (
            "2A_All216_PIT_15M_SpotAnchored_Depth20k",
            apply_causal_pit_mask(grid_60_core_preserved, pit_1d, min_3d_vol_usd=15e6, min_age_days=7, min_book_depth_usd=20_000.0, require_yahoo_spot_on_new=True),
            meta_v5, "US_EQUITY_ONLY",
        ),
        (
            "2B_All216_PIT_25M_SpotAnchored_Depth25k",
            apply_causal_pit_mask(grid_60_core_preserved, pit_1d, min_3d_vol_usd=25e6, min_age_days=7, min_book_depth_usd=25_000.0, require_yahoo_spot_on_new=True),
            meta_v5, "US_EQUITY_ONLY",
        ),
        (
            "2C_All216_PIT_35M_SpotAnchored_Depth30k",
            apply_causal_pit_mask(grid_60_core_preserved, pit_1d, min_3d_vol_usd=35e6, min_age_days=7, min_book_depth_usd=30_000.0, require_yahoo_spot_on_new=True),
            meta_v5, "US_EQUITY_ONLY",
        ),
        (
            "2D_All216_PIT_50M_SpotAnchored_Depth35k",
            apply_causal_pit_mask(grid_60_core_preserved, pit_1d, min_3d_vol_usd=50e6, min_age_days=7, min_book_depth_usd=35_000.0, require_yahoo_spot_on_new=True),
            meta_v5, "US_EQUITY_ONLY",
        ),
        (
            "2E_Core27Plus_PIT_35M_SpotAnchored_Depth30k",
            apply_causal_pit_mask(grid_60_core_preserved, pit_1d, min_3d_vol_usd=35e6, min_age_days=7, min_book_depth_usd=30_000.0, require_yahoo_spot_on_new=True, protect_core27=True, core27_syms=core_eq_syms),
            meta_v5, "US_EQUITY_ONLY",
        ),
    ]

    results = {}
    print("\n================ ALL-216 BINANCE US EQUITY POINT-IN-TIME DYNAMIC BACKTEST (100.00 USDT START, 2026-10-01 -> 2026-12-17) ================", flush=True)
    for name, g_df, m_log, af in experiments:
        eq_df, t_df, rep = simulate_v5_sidak_8spec_20x(g_df, m_log, cfg, start_utc="2026-10-01", mode="isolated_kelly_sprint", asset_filter=af)
        new_trades = t_df[~t_df["symbol"].isin(core_eq_syms | {"BTCUSDT", "ETHUSDT", "HYPEUSDT"})] if not t_df.empty else pd.DataFrame()
        new_pnl = float(new_trades["netPnlUsd"].sum()) if not new_trades.empty else 0.0
        new_wr = float((new_trades["netPnlUsd"] > 0).mean() * 100.0) if not new_trades.empty else 0.0
        new_syms_traded = sorted(new_trades["symbol"].unique().tolist()) if not new_trades.empty else []

        results[name] = {
            "finalEquity": rep["finalEquity"],
            "totalReturnPct": rep["totalReturnPct"],
            "maxDrawdownPct": rep["maxDrawdownPct"],
            "sharpeAnnual": rep["sharpeAnnual"],
            "totalTrades": rep["totalTrades"],
            "winRatePct": rep["winRatePct"],
            "profitFactor": rep["profitFactor"],
            "isolatedLiqCount": rep["isolatedLiqCount"],
            "minFreeCashUsd": round(float(rep.get("minFreeCashUsd", 0.0)), 4),
            "newPitTrades": int(len(new_trades)),
            "newPitWinRatePct": round(new_wr, 2),
            "newPitNetPnlUsd": round(new_pnl, 2),
            "newPitSymbolsTraded": new_syms_traded,
            "topSymbolContributors": rep.get("topSymbolContributors", []),
        }
        print(
            f"  {name:44s} | Eq=${rep['finalEquity']:8.2f} ({rep['totalReturnPct']:+8.2f}%) | "
            f"WR={rep['winRatePct']:5.2f}% ({rep['totalTrades']:2d} tr) | DD={rep['maxDrawdownPct']:6.2f}% | "
            f"Sharpe={rep['sharpeAnnual']:4.2f} | NewPIT={len(new_trades):2d} tr (${new_pnl:+7.2f}, WR={new_wr:5.1f}%) {new_syms_traded}",
            flush=True,
        )
        t_df.to_csv(PIT_DIR / f"trades_{name}.csv", index=False)

    out_rep = PIT_DIR / "pit_216_market_comparison_report.json"
    out_rep.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved full 216-stock PIT dynamic comparison report to {out_rep} in {time.time()-t0:.1f}s!", flush=True)


if __name__ == "__main__":
    main()
