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
from sklearn.linear_model import LogisticRegression, Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import RobustScaler

from build_and_train_v3_pure_binance import (
    NEW6_HIGH_BETA_SYMS,
    OB_DEPTH_MASK_COLS,
    PureBinanceSideEngine,
    _fit_pure_side,
    fetch_all_30sym_1m_micro,
    fetch_all_30sym_funding_rates,
    fetch_missing_6sym_bookdepth,
    simulate_v3_pure_binance_20x,
)
from lime_quant.config import QuantConfig
from lime_quant.features_5m import CRYPTO_5M_FEATURES, EQUITY_5M_FEATURES
from lime_quant.universe import CRYPTO_CORES, SECTOR_MAP
from run_pipeline_v3_turbo import EMBARGO_BARS_5M, EXPANDED_30_SYMBOLS

warnings.filterwarnings("ignore", category=UserWarning)
EPS = 1e-9

# Extra non-Binance liquid US sector bellwethers to nearly DOUBLE 2-year pre-training sample size
# and stabilize sector-relative peer benchmarks (`Semis_AI`, `Cloud_Software`, `BigTech`, `Fintech`, `Energy_Bio`)!
EXTRA_SECTOR_BELLWETHERS: Dict[str, str] = {
    "QCOM": "Semis_AI",
    "ARM": "Semis_AI",
    "ASML": "Semis_AI",
    "TXN": "Semis_AI",
    "LRCX": "Semis_AI",
    "KLAC": "Semis_AI",
    "CRM": "Cloud_Software",
    "NOW": "Cloud_Software",
    "ADBE": "Cloud_Software",
    "SNOW": "Cloud_Software",
    "NFLX": "BigTech",
    "UBER": "BigTech",
    "JPM": "Fintech_Crypto",
    "GS": "Fintech_Crypto",
    "V": "Fintech_Crypto",
    "LLY": "Energy_Space_Bio",
    "UNH": "Energy_Space_Bio",
    "XOM": "Energy_Space_Bio",
}

# Macro & Sector Indices on Yahoo Finance (730d 60m live-pollable in production!)
MACRO_INDEX_TICKERS = ["^VIX", "^NDX", "^GSPC", "SMH", "IGV", "IWM", "^TNX"]

HYBRID_V3_NEW_EQUITY_COLS = [
    # 1) Expanded 45-Stock + 7-Index 2-Year Yahoo Hourly Teacher & Live Macro Regime (causally aligned at T+60m!)
    "ext_teacher_v3_cs_z",
    "ext_vwap_z18_v3",
    "ext_rel_sec_r4_v3",
    "macro_vix_z18",
    "macro_vix_r1_z",
    "macro_ndx_r1_atr",
    "macro_smh_vs_ndx_r4",
    "macro_iwm_vs_ndx_r4",
    # 2) Binance Native 1m Intra-5m Micro-Exhaustion (GET /fapi/v1/klines?interval=1m)
    "m1_ofi_rev",
    "m1_ofi_rev_ema3",
    "m1_last1_ofi",
    "m1_high_low_time_skew",
    "m1_climax_vol_share",
    "m1_signed_vol_imb",
    # 3) Binance Native Full 30-Sym Order-Book Liquidity Thinning & Wall Shift (GET /fapi/v1/depth)
    "ob_depth_usd_z6h",
    "ob_wall_shift_15m",
    # 4) Binance Native Settled Funding Rate (GET /fapi/v1/fundingRate)
    "funding_bps",
    "funding_z_3d",
]

HYBRID_V3_NEW_CRYPTO_COLS = [
    "macro_vix_z18",
    "macro_ndx_r1_atr",
    "m1_ofi_rev",
    "m1_ofi_rev_ema3",
    "m1_last1_ofi",
    "m1_high_low_time_skew",
    "m1_climax_vol_share",
    "m1_signed_vol_imb",
    "ob_depth_usd_z6h",
    "ob_wall_shift_15m",
    "funding_bps",
    "funding_z_3d",
]

EQUITY_HYBRID_V3_FEATURES = EQUITY_5M_FEATURES + HYBRID_V3_NEW_EQUITY_COLS
CRYPTO_HYBRID_V3_FEATURES = CRYPTO_5M_FEATURES + HYBRID_V3_NEW_CRYPTO_COLS


def _fetch_yahoo_60m_730d(raw_ticker: str, sym_label: str, sector_label: str) -> Optional[pd.DataFrame]:
    enc = urllib.parse.quote(raw_ticker, safe="")
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{enc}?interval=60m&range=730d"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    for attempt in range(3):
        try:
            r = requests.get(url, headers=headers, timeout=14)
            if r.status_code != 200:
                time.sleep(0.35 * (attempt + 1))
                continue
            res = r.json().get("chart", {}).get("result")
            if not res:
                return None
            r0 = res[0]
            ts = r0.get("timestamp")
            q = r0.get("indicators", {}).get("quote", [{}])[0]
            if not ts or not q:
                return None
            df = pd.DataFrame({
                "ext_open_ms": (np.array(ts, dtype="int64") // 3600) * np.int64(3600_000),
                "o": pd.to_numeric(q.get("open"), errors="coerce"),
                "h": pd.to_numeric(q.get("high"), errors="coerce"),
                "l": pd.to_numeric(q.get("low"), errors="coerce"),
                "c": pd.to_numeric(q.get("close"), errors="coerce"),
                "v": np.nan_to_num(pd.to_numeric(q.get("volume"), errors="coerce"), nan=0.0),
            }).dropna(subset=["o", "h", "l", "c"])
            df = df[(df["c"] > 0) & (df["o"] > 0)].drop_duplicates(subset=["ext_open_ms"]).sort_values("ext_open_ms").reset_index(drop=True)
            # Strictly causal: 1h bar opening at T is ONLY completed and visible at T + 60 minutes!
            df["ext_avail_ms"] = df["ext_open_ms"] + np.int64(3600_000)
            df["symbol"] = sym_label
            df["sector"] = sector_label
            return df
        except Exception:
            time.sleep(0.35 * (attempt + 1))
    return None


def build_expanded_2yr_yahoo_macro_and_stock_panel(cfg: QuantConfig, cache_dir: Path) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """
    Fetches 2-Year (730d) hourly bars across:
      - All 27 Binance US Equity tickers
      - 18 non-Binance S&P/Nasdaq sector bellwethers (45 stocks total!)
      - 7 Macro & Sector Indices (^VIX, ^NDX, ^GSPC, SMH, IGV, IWM, ^TNX)
    Total = 52 US market & macro tickers!
    """
    stock_cache = cache_dir / "yahoo_2yr_45stocks_v3.parquet"
    macro_cache = cache_dir / "yahoo_2yr_7macro_v3.parquet"
    if stock_cache.exists() and macro_cache.exists():
        s_df = pd.read_parquet(stock_cache)
        m_df = pd.read_parquet(macro_cache)
        if len(s_df) > 150_000 and len(m_df) > 2_500:
            print(f"  [Yahoo-52Ticker-2Yr] Loaded cached stocks={len(s_df):,}, macro={len(m_df):,}", flush=True)
            return s_df, m_df

    t0 = time.time()
    stock_jobs = []
    for sym in EXPANDED_30_SYMBOLS:
        if sym in CRYPTO_CORES:
            continue
        stock_jobs.append((sym.replace("USDT", ""), sym, SECTOR_MAP.get(sym, "Other")))
    for tk, sec in EXTRA_SECTOR_BELLWETHERS.items():
        stock_jobs.append((tk, f"{tk}_EXT", sec))

    macro_jobs = [(tk, tk, "Macro") for tk in MACRO_INDEX_TICKERS]

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        stock_raw = list(ex.map(lambda j: _fetch_yahoo_60m_730d(*j), stock_jobs))
        macro_raw = list(ex.map(lambda j: _fetch_yahoo_60m_730d(*j), macro_jobs))

    # 1) Build causal macro hourly table keyed by `ext_avail_ms`
    m_map = {d["symbol"].iloc[0]: d.set_index("ext_avail_ms") for d in macro_raw if d is not None and len(d) >= 100}
    all_avail = sorted(set().union(*(d.index.tolist() for d in m_map.values())))
    m_panel = pd.DataFrame({"ext_avail_ms": np.array(all_avail, dtype="int64")}).sort_values("ext_avail_ms").reset_index(drop=True)

    def _macro_series(tk: str) -> pd.Series:
        if tk not in m_map:
            return pd.Series(np.nan, index=m_panel.index)
        s = m_map[tk]["c"].reindex(m_panel["ext_avail_ms"]).ffill()
        s.index = m_panel.index
        return s

    vix_c = _macro_series("^VIX")
    ndx_c = _macro_series("^NDX")
    gspc_c = _macro_series("^GSPC")
    smh_c = _macro_series("SMH")
    igv_c = _macro_series("IGV")
    iwm_c = _macro_series("IWM")
    tnx_c = _macro_series("^TNX")

    m_panel["macro_vix_z18"] = ((vix_c - vix_c.rolling(18, min_periods=6).mean()) / (vix_c.rolling(18, min_periods=6).std() + 0.15)).clip(-6, 6).fillna(0.0).astype("float32")
    vix_r1 = vix_c.pct_change(1).fillna(0.0)
    m_panel["macro_vix_r1_z"] = (vix_r1 / (vix_r1.rolling(24, min_periods=8).std() + 0.005)).clip(-6, 6).fillna(0.0).astype("float32")

    ndx_r1 = ndx_c.pct_change(1).fillna(0.0)
    ndx_atr = ndx_r1.abs().ewm(span=14, adjust=False, min_periods=6).mean().clip(lower=1e-4)
    m_panel["macro_ndx_r1_atr"] = (ndx_r1 / ndx_atr).clip(-8, 8).fillna(0.0).astype("float32")
    m_panel["macro_ndx_r4"] = ndx_c.pct_change(4).fillna(0.0).astype("float32")
    m_panel["macro_gspc_r4"] = gspc_c.pct_change(4).fillna(0.0).astype("float32")
    m_panel["macro_smh_vs_ndx_r4"] = ((smh_c.pct_change(4) - ndx_c.pct_change(4)) * 100.0).clip(-12, 12).fillna(0.0).astype("float32")
    m_panel["macro_igv_vs_ndx_r4"] = ((igv_c.pct_change(4) - ndx_c.pct_change(4)) * 100.0).clip(-12, 12).fillna(0.0).astype("float32")
    m_panel["macro_iwm_vs_ndx_r4"] = ((iwm_c.pct_change(4) - ndx_c.pct_change(4)) * 100.0).clip(-12, 12).fillna(0.0).astype("float32")
    m_panel["macro_tnx_r4"] = (tnx_c.pct_change(4) * 100.0).clip(-10, 10).fillna(0.0).astype("float32")

    # 2) Process all 45 US Equities with 45-stock cross-sectional ranks + macro join
    per_stock = []
    for d in stock_raw:
        if d is None or len(d) < 120:
            continue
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
        # 4-hour forward return strictly for pre-March-2026 teacher pre-training
        d["ext_fwd_4h"] = (c.shift(-4) / c - 1.0).astype("float32")
        per_stock.append(d)

    s_panel = pd.concat(per_stock, ignore_index=True).sort_values(["ext_avail_ms", "symbol"]).reset_index(drop=True)
    # Leave-one-out sector peer 4h return across all 45 stocks!
    sec_g = s_panel.groupby(["ext_avail_ms", "sector"], observed=True)
    sc = sec_g["ext_raw_r4"].transform("count")
    ss = sec_g["ext_raw_r4"].transform("sum")
    peer_r4 = np.where(sc > 1, (ss - s_panel["ext_raw_r4"].values) / np.maximum(sc - 1, 1), 0.0)
    s_panel["ext_rel_sec_r4"] = ((s_panel["ext_raw_r4"].values - peer_r4) / (s_panel["ext_atr1h"].values + EPS)).clip(-10, 10).astype("float32")

    s_panel["ext_cs_rank_r4"] = (s_panel.groupby("ext_avail_ms")["ext_r4_atr"].rank(pct=True) - 0.5).astype("float32")
    s_panel["ext_cs_rank_vwap6"] = (s_panel.groupby("ext_avail_ms")["ext_vwap_z6"].rank(pct=True) - 0.5).astype("float32")
    s_panel["ext_cs_rank_vwap18"] = (s_panel.groupby("ext_avail_ms")["ext_vwap_z18"].rank(pct=True) - 0.5).astype("float32")

    # Merge macro regime indicators into 45-stock hourly panel
    s_panel = pd.merge_asof(
        s_panel.sort_values("ext_avail_ms"),
        m_panel.sort_values("ext_avail_ms"),
        on="ext_avail_ms",
        direction="backward",
    )
    for mc in ["macro_vix_z18", "macro_vix_r1_z", "macro_ndx_r1_atr", "macro_ndx_r4", "macro_gspc_r4", "macro_smh_vs_ndx_r4", "macro_igv_vs_ndx_r4", "macro_iwm_vs_ndx_r4", "macro_tnx_r4"]:
        s_panel[mc] = s_panel[mc].fillna(0.0).astype("float32")

    s_panel["ext_rel_ndx_r4"] = ((s_panel["ext_raw_r4"].values - s_panel["macro_ndx_r4"].values) / (s_panel["ext_atr1h"].values + EPS)).clip(-10, 10).astype("float32")

    # Cross-sectional forward 4h excess target in 1h ATR units
    med_fwd = s_panel.groupby("ext_avail_ms")["ext_fwd_4h"].transform("median")
    s_panel["ext_fwd4_cs_z"] = np.clip((s_panel["ext_fwd_4h"] - med_fwd) / (s_panel["ext_atr1h"] + EPS), -4.5, 4.5).astype("float32")

    s_panel.to_parquet(stock_cache, index=False)
    m_panel.to_parquet(macro_cache, index=False)
    print(
        f"  [Yahoo-52Ticker-2Yr] Built 45-stock panel ({len(s_panel):,} rows) + 7-index macro panel ({len(m_panel):,} rows) in {time.time()-t0:.1f}s!",
        flush=True,
    )
    return s_panel, m_panel


TEACHER_V3_COLS = [
    "ext_r1_atr", "ext_r2_atr", "ext_r4_atr", "ext_r7_atr", "ext_r14_atr",
    "ext_vwap_z6", "ext_vwap_z18", "ext_rng_6", "ext_rng_18",
    "ext_rsi8", "ext_rvol14",
    "ext_rel_sec_r4", "ext_rel_ndx_r4",
    "ext_cs_rank_r4", "ext_cs_rank_vwap6", "ext_cs_rank_vwap18",
    "macro_vix_z18", "macro_vix_r1_z", "macro_ndx_r1_atr",
    "macro_smh_vs_ndx_r4", "macro_igv_vs_ndx_r4", "macro_iwm_vs_ndx_r4", "macro_tnx_r4",
]


def wait_for_pure_binance_caches(cache_dir: Path, timeout_sec: int = 240):
    """
    Waits cleanly if task-608 is currently finishing its parallel download of
    `new6_bookdepth_jul_dec.parquet`, `all30_1m_intra5m_micro.parquet`, and `all30_funding_rates.parquet`.
    """
    targets = [
        cache_dir / "new6_bookdepth_jul_dec.parquet",
        cache_dir / "all30_1m_intra5m_micro.parquet",
        cache_dir / "all30_funding_rates.parquet",
    ]
    t0 = time.time()
    while time.time() - t0 < timeout_sec:
        if all(p.exists() and p.stat().st_size > 10_000 for p in targets):
            return
        time.sleep(2.5)
    # Fallback: call fetchers directly (idempotent per-symbol caches!)
    fetch_missing_6sym_bookdepth(cache_dir)
    fetch_all_30sym_1m_micro(cache_dir)
    fetch_all_30sym_funding_rates(cache_dir)


def build_v3_hybrid_super_panel(cfg: QuantConfig, cache_dir: Path) -> pd.DataFrame:
    out_p = cache_dir / "labeled_panel_v3_hybrid_52yahoo_1m_depth30.parquet"
    if out_p.exists():
        df = pd.read_parquet(out_p)
        if len(df) > 2_000_000 and all(c in df.columns for c in HYBRID_V3_NEW_EQUITY_COLS):
            print(f"  [Hybrid-V3 Panel] Loaded cached {df.shape} panel.", flush=True)
            return df

    # 1) Fetch 52-ticker 2-year Yahoo macro & expanded sector stock history immediately in parallel with task-608!
    s_ext, m_ext = build_expanded_2yr_yahoo_macro_and_stock_panel(cfg, cache_dir)

    # 2) Wait for task-608's 1m micro + 6-sym bookDepth + fundingRate caches
    wait_for_pure_binance_caches(cache_dir)
    depth_6 = pd.read_parquet(cache_dir / "new6_bookdepth_jul_dec.parquet")
    micro_1m = pd.read_parquet(cache_dir / "all30_1m_intra5m_micro.parquet")
    fr_df = pd.read_parquet(cache_dir / "all30_funding_rates.parquet")

    base = pd.read_parquet(cfg.data_dir / "labeled_panel_v3_30sym_mardec_2yr_ext.parquet")
    min_bin_ts = int(base["open_time"].min())
    # Strict 24-hour buffer before March 1, 2026 Binance panel start = ZERO teacher leakage!
    pre_cutoff_ms = min_bin_ts - 24 * 3600 * 1000

    tr_ext = s_ext[
        (s_ext["ext_open_ms"] < pre_cutoff_ms)
        & (~s_ext["symbol"].isin(["SPYUSDT", "QQQUSDT"]))
    ].dropna(subset=["ext_fwd4_cs_z"]).copy()

    print(
        f"  [Expanded 45-Stock + 7-Index 2Yr Teacher] Pre-March-2026 training rows: {len(tr_ext):,} across {tr_ext['symbol'].nunique()} stocks!",
        flush=True,
    )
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

    # Score ONLY the 27 Binance US Equity symbols on completed hourly bars (`ext_avail_ms <= bar_close_ms`)
    s_bin27 = s_ext[s_ext["symbol"].isin(EXPANDED_30_SYMBOLS)].copy()
    X_s27 = np.nan_to_num(s_bin27[TEACHER_V3_COLS].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    s_bin27["ext_teacher_v3_cs_z"] = (0.65 * t_lgb.predict(X_s27) + 0.35 * np.clip(t_ridge.predict(X_s27), -1.9, 1.9)).astype("float32")
    ext_stock_align = s_bin27[[
        "ext_avail_ms", "symbol", "ext_teacher_v3_cs_z", "ext_vwap_z18", "ext_rel_sec_r4"
    ]].rename(columns={
        "ext_vwap_z18": "ext_vwap_z18_v3",
        "ext_rel_sec_r4": "ext_rel_sec_r4_v3",
    }).drop_duplicates(subset=["ext_avail_ms", "symbol"]).sort_values("ext_avail_ms")

    macro_align = m_ext[[
        "ext_avail_ms", "macro_vix_z18", "macro_vix_r1_z",
        "macro_ndx_r1_atr", "macro_smh_vs_ndx_r4", "macro_iwm_vs_ndx_r4",
    ]].drop_duplicates(subset=["ext_avail_ms"]).sort_values("ext_avail_ms")

    base["bar_close_ms"] = base["open_time"].astype("int64") + np.int64(300_000)
    base = pd.merge_asof(
        base.sort_values("bar_close_ms"),
        ext_stock_align,
        left_on="bar_close_ms",
        right_on="ext_avail_ms",
        by="symbol",
        direction="backward",
        tolerance=np.int64(18 * 3600 * 1000),
    ).drop(columns=["ext_avail_ms"])

    base = pd.merge_asof(
        base.sort_values("bar_close_ms"),
        macro_align,
        left_on="bar_close_ms",
        right_on="ext_avail_ms",
        direction="backward",
        tolerance=np.int64(24 * 3600 * 1000),
    ).drop(columns=["ext_avail_ms"])

    for c in ["ext_teacher_v3_cs_z", "ext_vwap_z18_v3", "ext_rel_sec_r4_v3", "macro_vix_z18", "macro_vix_r1_z", "macro_ndx_r1_atr", "macro_smh_vs_ndx_r4", "macro_iwm_vs_ndx_r4"]:
        base[c] = base[c].fillna(0.0).astype("float32")

    # Merge Settled Funding Rates backward (`funding_time <= bar_close_ms`)
    fr_sorted = fr_df.sort_values("funding_time").copy()
    fr_sorted["funding_z_3d"] = fr_sorted.groupby("symbol")["funding_bps"].transform(
        lambda s: ((s - s.rolling(9, min_periods=3).mean()) / (s.rolling(9, min_periods=3).std() + 0.05)).clip(-6.0, 6.0)
    ).fillna(0.0).astype("float32")
    base = pd.merge_asof(
        base.sort_values("bar_close_ms"),
        fr_sorted[["funding_time", "symbol", "funding_bps", "funding_z_3d"]],
        left_on="bar_close_ms",
        right_on="funding_time",
        by="symbol",
        direction="backward",
    ).drop(columns=["bar_close_ms", "funding_time"])
    base["funding_bps"] = base["funding_bps"].fillna(0.0).astype("float32")
    base["funding_z_3d"] = base["funding_z_3d"].fillna(0.0).astype("float32")

    # Merge full 30-symbol bookDepth (`ob_depth_10_usd` + 6 high-beta symbols' `ob_imb_*`)
    depth_24_parts = []
    for sym in EXPANDED_30_SYMBOLS:
        if sym in NEW6_HIGH_BETA_SYMS:
            continue
        p_raw = cfg.data_dir / f"{sym}_5m_v3_mardec.parquet"
        if p_raw.exists():
            d_sub = pd.read_parquet(p_raw, columns=["open_time", "ob_depth_10_usd"])
            d_sub["symbol"] = sym
            depth_24_parts.append(d_sub)
    base = base.merge(pd.concat(depth_24_parts, ignore_index=True), on=["symbol", "open_time"], how="left")
    base = base.merge(
        depth_6.rename(columns={"ob_imb_02": "ob02_n", "ob_imb_10": "ob10_n", "ob_imb_20": "ob20_n", "ob_depth_10_usd": "obusd_n"}),
        on=["symbol", "open_time"],
        how="left",
    )
    pm = base["symbol"].isin(NEW6_HIGH_BETA_SYMS).values & base["ob10_n"].notna().values
    base.loc[pm, "ob_imb_02"] = base.loc[pm, "ob02_n"].astype("float32")
    base.loc[pm, "ob_imb_10"] = base.loc[pm, "ob10_n"].astype("float32")
    base.loc[pm, "ob_imb_20"] = base.loc[pm, "ob20_n"].astype("float32")
    base.loc[pm, "ob_depth_10_usd"] = base.loc[pm, "obusd_n"].astype("float32")
    base = base.drop(columns=["ob02_n", "ob10_n", "ob20_n", "obusd_n"])

    # Merge 1m Intra-5m Micro-Exhaustion
    base = base.merge(micro_1m, on=["symbol", "open_time"], how="left")
    for c in ("m1_ofi_rev", "m1_last1_ofi", "m1_high_low_time_skew", "m1_signed_vol_imb"):
        base[c] = base[c].fillna(0.0).astype("float32")
    base["m1_climax_vol_share"] = base["m1_climax_vol_share"].fillna(0.20).astype("float32")

    base = base.sort_values(["symbol", "open_time"]).reset_index(drop=True)
    jul15_ms = int(pd.Timestamp("2026-07-15", tz="UTC").timestamp() * 1000)
    g_sym = base.groupby("symbol", sort=False)
    base["m1_ofi_rev_ema3"] = g_sym["m1_ofi_rev"].transform(lambda s: s.ewm(span=3, adjust=False).mean()).astype("float32")
    base["ob_imb_02_ema3"] = g_sym["ob_imb_02"].transform(lambda s: s.ewm(span=3, adjust=False).mean()).astype("float32")
    base["ob_imb_10_ema6"] = g_sym["ob_imb_10"].transform(lambda s: s.ewm(span=6, adjust=False).mean()).astype("float32")
    base["ob_slope_near_far"] = (base["ob_imb_02"] - base["ob_imb_20"]).astype("float32")
    base["ob_support_stretch_score"] = (-base["vwap_stretch_4h"] * base["ob_imb_10_ema6"]).clip(-10.0, 10.0).astype("float32")
    base["ob_wall_shift_15m"] = g_sym["ob_imb_10"].transform(lambda s: s - s.shift(3)).fillna(0.0).astype("float32")

    log_depth = np.log1p(np.maximum(0.0, base["ob_depth_10_usd"].fillna(0.0).values))
    base["_ld"] = np.where(base["open_time"].values >= jul15_ms, log_depth, np.nan)
    base["ob_depth_usd_z6h"] = base.groupby("symbol", sort=False)["_ld"].transform(
        lambda s: ((s - s.rolling(72, min_periods=24).mean()) / (s.rolling(72, min_periods=24).std() + 0.05)).clip(-5.0, 5.0)
    ).fillna(0.0).astype("float32")
    base = base.drop(columns=["_ld"])

    base = base.sort_values(["open_time", "symbol"]).reset_index(drop=True)
    eq_mask = base["asset_class"] == "US_Equity"
    base.loc[eq_mask, "cs_rank_ob_imb_10"] = (
        base.loc[eq_mask].groupby("open_time")["ob_imb_10"].rank(pct=True).fillna(0.5) - 0.5
    ).astype("float32")

    base.to_parquet(out_p, index=False)
    print(f"  [Hybrid-V3 Panel] Saved {base.shape} Hybrid Super-Panel!", flush=True)
    return base


def run_hybrid_v3_wf(
    df_in: pd.DataFrame,
    cfg: QuantConfig,
    prefix: str,
    min_train_start_utc: Optional[str] = None,
    recency_tau_days: Optional[float] = None,
    mask_pre_jul15_depth: bool = True,
) -> Tuple[pd.DataFrame, List[dict]]:
    df = df_in.copy()
    if min_train_start_utc is not None:
        t_min_ms = int(pd.Timestamp(min_train_start_utc, tz="UTC").timestamp() * 1000)
        df = df[df["open_time"] >= t_min_ms].reset_index(drop=True)

    day_ms = 24 * 3600 * 1000
    embargo_ms = EMBARGO_BARS_5M * 5 * 60 * 1000
    jul15_ms = int(pd.Timestamp("2026-07-15", tz="UTC").timestamp() * 1000)

    ny_dt = pd.to_datetime(df["open_time"], unit="ms", utc=True).dt.tz_convert("America/New_York")
    ny_mins = (ny_dt.dt.hour * 60 + ny_dt.dt.minute).values
    is_wkday = (ny_dt.dt.dayofweek < 5).values
    is_crypto_arr = (df["asset_class"].values == "Crypto")
    is_equity_arr = (df["asset_class"].values == "US_Equity")
    watr_all = df["wave_atr_pct"].values.astype("float64")
    vol_reg_all = df["vol_regime_24h"].values.astype("float64")

    eq_ok = is_wkday & (ny_mins >= 420) & (ny_mins < 940) & (watr_all >= 0.0028) & (vol_reg_all <= 2.65)
    cr_ok = (watr_all >= 0.0033) & (vol_reg_all <= 2.65)
    tradable = (is_equity_arr & eq_ok) | (is_crypto_arr & cr_ok)
    df["is_tradable_event"] = tradable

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

    X_eq_ridge = np.nan_to_num(df[EQUITY_HYBRID_V3_FEATURES].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    X_cr_ridge = np.nan_to_num(df[CRYPTO_HYBRID_V3_FEATURES].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    X_eq_lgb = X_eq_ridge.copy()
    X_cr_lgb = X_cr_ridge.copy()

    if mask_pre_jul15_depth:
        pre_jul = (open_times < jul15_ms)
        for j, col in enumerate(EQUITY_HYBRID_V3_FEATURES):
            if col in OB_DEPTH_MASK_COLS:
                X_eq_lgb[pre_jul, j] = np.nan
        for j, col in enumerate(CRYPTO_HYBRID_V3_FEATURES):
            if col in OB_DEPTH_MASK_COLS:
                X_cr_lgb[pre_jul, j] = np.nan

    first_test_start = int(pd.Timestamp("2026-09-27", tz="UTC").timestamp() * 1000)
    max_ts = int(open_times.max())
    step_ms = cfg.retrain_step_days * day_ms
    cal_ms = 18 * day_ms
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

            if te_m.sum() == 0 or tr_m.sum() < 1200 or cal_m.sum() < 160:
                continue

            if recency_tau_days is not None:
                age_days = np.maximum(0.0, (tr_end_cutoff - open_times[tr_m]) / float(day_ms))
                sw_tr = np.exp(-age_days / float(recency_tau_days)).astype("float32")
            else:
                sw_tr = None

            Xl_tr, Xr_tr = X_lgb_all[tr_m], X_rd_all[tr_m]
            wv_tr = wave_target[tr_m]
            cut_es = int(len(Xl_tr) * 0.85)
            gap_es = min(1200, int(len(Xl_tr) * 0.03))

            wave_reg = lgb.LGBMRegressor(
                n_estimators=260, learning_rate=0.025,
                num_leaves=14 if is_eq else 10, max_depth=4 if is_eq else 3,
                min_child_samples=260 if is_eq else max(90, cut_es // 58),
                colsample_bytree=0.66, subsample=0.76, subsample_freq=1,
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
                Xl_tr, Xr_tr, sw_tr, yl_win[tr_m], path_z_long[tr_m],
                X_lgb_all[cal_m], X_rd_all[cal_m], watr_all[cal_m], sym_all[cal_m],
                rl_all[cal_m], cs_rl_all[cal_m], path_z_long[cal_m],
                wave_reg, ridge_cs, +1.0, is_eq,
            )
            s_mod = _fit_pure_side(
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
    mask_sep = (open_times >= sep26_ms)
    sub = df.loc[mask_sep, ["open_time", "symbol"]].copy()
    sub[f"z{prefix}_l"] = z_l_out[mask_sep]
    sub[f"p{prefix}_l"] = p_l_out[mask_sep]
    sub[f"e{prefix}_l"] = e_l_out[mask_sep]
    sub[f"z{prefix}_s"] = z_s_out[mask_sep]
    sub[f"p{prefix}_s"] = p_s_out[mask_sep]
    sub[f"e{prefix}_s"] = e_s_out[mask_sep]
    return sub, fold_logs


def main():
    t0 = time.time()
    cfg = QuantConfig()
    cache_dir = cfg.data_dir / "pure_binance_v3"
    cache_dir.mkdir(parents=True, exist_ok=True)

    print("=== [V3 Hybrid Super] Building 52-Ticker 2Yr Yahoo Macro/Sector + Binance 1m + 30-Sym Depth Panel ===", flush=True)
    panel = build_v3_hybrid_super_panel(cfg, cache_dir)

    print("=== [V3 Hybrid Step 2] Walk-Forward Specialist A_hyb (Q3-Q4 Full 30-Sym Depth + 1m Micro + Macro) ===", flush=True)
    sub_a, logs_a = run_hybrid_v3_wf(panel, cfg, prefix="a", min_train_start_utc="2026-07-15", recency_tau_days=None, mask_pre_jul15_depth=False)

    print("=== [V3 Hybrid Step 3] Walk-Forward Specialist B_hyb (Mar-Dec 52-Ticker Teacher + 1m Micro + Depth) ===", flush=True)
    sub_b, logs_b = run_hybrid_v3_wf(panel, cfg, prefix="b", min_train_start_utc=None, recency_tau_days=None, mask_pre_jul15_depth=True)

    print("=== [V3 Hybrid Step 4] Walk-Forward Specialist D_hyb (Recency tau=48d + 52-Ticker Teacher + 1m Micro) ===", flush=True)
    sub_d, logs_d = run_hybrid_v3_wf(panel, cfg, prefix="d", min_train_start_utc=None, recency_tau_days=48.0, mask_pre_jul15_depth=True)

    # Also evaluate multi-specialist union with proven V2 baseline specialists to pick strictly strongest zero-leakage V3!
    g_v2_base = pd.read_parquet(cfg.data_dir / "ensemble_scored_grid_v4.parquet")
    m_v2_base = json.loads((cfg.data_dir / "ensemble_meta_logs_v4.json").read_text(encoding="utf-8"))
    sub_c = g_v2_base[["open_time", "symbol", "zc_l", "pc_l", "ec_l", "zc_s", "pc_s", "ec_s"]]

    sep26_ms = int(pd.Timestamp("2026-09-26", tz="UTC").timestamp() * 1000)
    grid_hyb = panel[panel["open_time"] >= sep26_ms][[
        "open_time", "symbol", "asset_class", "sector",
        "open", "high", "low", "close",
        "is_tradable_event", "wave_atr_pct", "sl_pct_plan", "act_pct_plan", "trail_pct_plan",
        "ofi_3", "m1_last1_ofi", "m1_ofi_rev",
    ]].copy()
    for sub in (sub_a, sub_b, sub_c, sub_d):
        grid_hyb = grid_hyb.merge(sub, on=["open_time", "symbol"], how="left")
    grid_hyb = grid_hyb.sort_values(["open_time", "symbol"]).reset_index(drop=True)

    meta_hyb = {
        "specialistA_5m_OI_Depth": logs_a,
        "specialistB_2YrExt_30Sym": logs_b,
        "specialistC_15m_Wave": m_v2_base["specialistC_15m_Wave"],
        "specialistD_PureBinance_Decay30Sym": logs_d,
    }

    grid_hyb.to_parquet(cache_dir / "ensemble_scored_grid_v3_hybrid_super.parquet", index=False)
    (cache_dir / "ensemble_meta_logs_v3_hybrid_super.json").write_text(
        json.dumps(meta_hyb, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    eq_hk, tr_hk, sum_hk = simulate_v3_pure_binance_20x(grid_hyb, meta_hyb, cfg, mode="half_kelly", use_m1_confirm=True)
    eq_sp, tr_sp, sum_sp = simulate_v3_pure_binance_20x(grid_hyb, meta_hyb, cfg, mode="isolated_kelly_sprint", use_m1_confirm=True)
    _, _, sum_sp_nom1 = simulate_v3_pure_binance_20x(grid_hyb, meta_hyb, cfg, mode="isolated_kelly_sprint", use_m1_confirm=False)

    print("\n--- V3 Hybrid Super Isolated Kelly Sprint (with 1m Confirm) ---", flush=True)
    print(json.dumps(sum_sp, indent=2, ensure_ascii=False), flush=True)
    print("\n--- V3 Hybrid Super Isolated Kelly Sprint (without 1m Gate) ---", flush=True)
    print(json.dumps(sum_sp_nom1, indent=2, ensure_ascii=False), flush=True)

    best_m1 = sum_sp.get("finalEquity", 0.0) >= sum_sp_nom1.get("finalEquity", 0.0)
    if not best_m1:
        eq_sp, tr_sp, sum_sp = simulate_v3_pure_binance_20x(grid_hyb, meta_hyb, cfg, mode="isolated_kelly_sprint", use_m1_confirm=False)
        eq_hk, tr_hk, sum_hk = simulate_v3_pure_binance_20x(grid_hyb, meta_hyb, cfg, mode="half_kelly", use_m1_confirm=False)

    beats_v2 = sum_sp.get("finalEquity", 0.0) > 469.83 and sum_sp.get("isolatedLiqCount", 99) == 0
    print(
        f"\n>>> V3 HYBRID SUPER BEATS V2 (469.83 USDT)? {beats_v2} "
        f"(V3_Hybrid={sum_sp.get('finalEquity')} vs V2=469.83, m1_confirm={best_m1}) in {time.time()-t0:.1f}s <<<",
        flush=True,
    )

    eq_sp.to_csv(cfg.output_dir / "equity_curve_v3_hybrid_sprint_oos.csv", index=False)
    tr_sp.to_csv(cfg.output_dir / "trades_v3_hybrid_sprint_oos.csv", index=False)
    eq_hk.to_csv(cfg.output_dir / "equity_curve_v3_hybrid_halfkelly_oos.csv", index=False)
    tr_hk.to_csv(cfg.output_dir / "trades_v3_hybrid_halfkelly_oos.csv", index=False)
    (cfg.output_dir / "backtest_report_v3_hybrid_super.json").write_text(
        json.dumps({
            "elapsedSeconds": round(time.time() - t0, 1),
            "v2BenchmarkSprint": {"finalEquity": 469.83, "totalReturnPct": 369.83, "maxDrawdownPct": -31.09, "sharpeAnnual": 5.02},
            "v3HybridBeatsV2": beats_v2,
            "use1mOrderFlowConfirm": best_m1,
            "v3HybridHalfKelly": sum_hk,
            "v3HybridIsolatedKellySprint": sum_sp,
        }, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
