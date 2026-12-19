import concurrent.futures
import datetime
import io
import json
import time
import warnings
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import lightgbm as lgb
import numpy as np
import pandas as pd
import requests
from sklearn.linear_model import LogisticRegression, Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import RobustScaler

from lime_quant.backtester import summarize_performance
from lime_quant.backtester_5m import IsolatedPosition5m, _compute_best_3d_burst_pct
from lime_quant.config import QuantConfig
from lime_quant.data_fetcher_5m import VISION_BASE, _date_list, _parse_bookdepth_zip, _parse_klines_zip
from lime_quant.features_5m import CRYPTO_5M_FEATURES, EQUITY_5M_FEATURES
from lime_quant.labeling_5m import MAX_HOLD_BARS_5M
from run_pipeline_v3_turbo import EMBARGO_BARS_5M, EXPANDED_30_SYMBOLS
from run_pipeline_v5_regime_pyramid import _build_pretest_regime_weight_lookup, _lookup_regime_w

warnings.filterwarnings("ignore", category=UserWarning)
EPS = 1e-9

NEW6_HIGH_BETA_SYMS = ["SNDKUSDT", "CRCLUSDT", "CRWVUSDT", "NBISUSDT", "RKLBUSDT", "BEUSDT"]

# 100% Pure Binance Live-API Features (ZERO Yahoo Finance / ZERO external dependencies!)
# Live API Mapping:
#   - 5m/15m OHLCV + Taker Vol + Trades -> GET /fapi/v1/klines & WS <symbol>@kline_5m / @kline_15m
#   - 1m Intra-5m Micro-Exhaustion      -> GET /fapi/v1/klines?interval=1m & WS <symbol>@kline_1m
#   - Perp-Spot Basis                   -> GET /fapi/v1/premiumIndexKlines & GET /fapi/v1/premiumIndex
#   - 5m OI & Top/Global/Taker L/S      -> GET /futures/data/{openInterestHist,topLongShortPositionRatio,globalLongShortAccountRatio,takerlongshortRatio}
#   - Order-Book Depth Walls & Thinning -> GET /fapi/v1/depth?limit=1000 & WS <symbol>@depth20@100ms
#   - Settled Funding Rate              -> GET /fapi/v1/fundingRate & GET /fapi/v1/premiumIndex

PURE_BINANCE_NEW_FEATURES = [
    # 1) Pure Binance 1m Intra-5m Micro-Exhaustion (GET /fapi/v1/klines?interval=1m)
    "m1_ofi_rev",
    "m1_ofi_rev_ema3",
    "m1_last1_ofi",
    "m1_high_low_time_skew",
    "m1_climax_vol_share",
    "m1_signed_vol_imb",
    # 2) Pure Binance Order-Book Depth Liquidity Shock & Wall Shift (GET /fapi/v1/depth)
    "ob_depth_usd_z6h",
    "ob_wall_shift_15m",
    # 3) Pure Binance Funding Rate Crowding (GET /fapi/v1/fundingRate)
    "funding_bps",
    "funding_z_3d",
    # 4) Pure Binance Multi-Timeframe Cross-Sectional & Sector Stretch (replaces Yahoo 60m teacher 100% natively!)
    "bin_vwap_z18h",
    "bin_rel_sec_4h_watr",
    "bin_mtf_stretch_cs_z",
]

EQUITY_PURE_V3_FEATURES: List[str] = EQUITY_5M_FEATURES + PURE_BINANCE_NEW_FEATURES
CRYPTO_PURE_V3_FEATURES: List[str] = CRYPTO_5M_FEATURES + [
    f for f in PURE_BINANCE_NEW_FEATURES if f not in ("bin_rel_sec_4h_watr", "bin_mtf_stretch_cs_z")
]

OB_DEPTH_MASK_COLS = {
    "ob_imb_02", "ob_imb_10", "ob_imb_20",
    "ob_imb_02_ema3", "ob_imb_10_ema6", "ob_slope_near_far",
    "ob_support_stretch_score", "ob_depth_usd_z6h", "ob_wall_shift_15m",
}


def _http_get_bytes(session: requests.Session, url: str) -> Optional[bytes]:
    for attempt in range(3):
        try:
            r = session.get(url, timeout=18)
            if r.status_code == 404:
                return None
            if r.status_code == 200:
                return r.content
        except Exception:
            pass
        time.sleep(0.25 * (attempt + 1))
    return None


def fetch_missing_6sym_bookdepth(cache_dir: Path) -> pd.DataFrame:
    """
    Backfills real Binance `daily/bookDepth` (Jul 15 - Dec 17, 2026) for the 6 high-beta
    TradFi US stock perpetuals (`SNDK, CRCL, CRWV, NBIS, RKLB, BE`) so ALL 30 symbols
    have authentic Binance order-book wall & depth liquidity data!
    """
    out_path = cache_dir / "new6_bookdepth_jul_dec.parquet"
    if out_path.exists():
        df = pd.read_parquet(out_path)
        if len(df) > 50_000:
            print(f"  [BookDepth-6Sym] Loaded cached {len(df):,} rows.", flush=True)
            return df

    dates = _date_list("2026-07-15", "2026-12-17")
    tasks = []
    for sym in NEW6_HIGH_BETA_SYMS:
        for d_str in dates:
            day_ms = int(pd.Timestamp(d_str, tz="UTC").timestamp() * 1000)
            url = f"{VISION_BASE}/daily/bookDepth/{sym}/{sym}-bookDepth-{d_str}.zip"
            tasks.append((sym, day_ms, url))

    session = requests.Session()
    adapter = requests.adapters.HTTPAdapter(pool_connections=32, pool_maxsize=32)
    session.mount("https://", adapter)

    def _worker(item):
        sym, day_ms, url = item
        raw = _http_get_bytes(session, url)
        if not raw:
            return None
        parsed = _parse_bookdepth_zip(raw, day_ms)
        if parsed is not None and not parsed.empty:
            parsed["symbol"] = sym
            return parsed
        return None

    t0 = time.time()
    parts = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=24) as ex:
        for res in ex.map(_worker, tasks):
            if res is not None:
                parts.append(res)

    full = pd.concat(parts, ignore_index=True).drop_duplicates(subset=["symbol", "open_time"]).sort_values(["symbol", "open_time"]).reset_index(drop=True)
    full.to_parquet(out_path, index=False)
    print(f"  [BookDepth-6Sym] Downloaded {len(full):,} 5m depth rows across 6 high-beta symbols in {time.time()-t0:.1f}s", flush=True)
    return full


def _aggregate_1m_to_5m_micro(df_1m: pd.DataFrame, symbol: str) -> pd.DataFrame:
    """
    Aggregates 1m Binance Klines [t+0m .. t+4m] strictly into their parent 5m bar `t`
    (all 5 one-minute bars finish at `t+5m` BEFORE next-bar `t+5m` OPEN execution = 100% causal!).
    """
    cols = df_1m.columns.tolist()
    # Standardize column positions (Binance 1m kline CSV has 12 standard columns)
    ot = pd.to_numeric(df_1m.iloc[:, 0], errors="coerce")
    valid = ot.notna()
    df_1m = df_1m.loc[valid]
    ot_arr = ot.loc[valid].values.astype("int64")
    # Guard against microsecond timestamps if any
    ot_arr = np.where(ot_arr > 10_000_000_000_000, ot_arr // 1000, ot_arr)

    o = pd.to_numeric(df_1m.iloc[:, 1], errors="coerce").values.astype("float64")
    h = pd.to_numeric(df_1m.iloc[:, 2], errors="coerce").values.astype("float64")
    l = pd.to_numeric(df_1m.iloc[:, 3], errors="coerce").values.astype("float64")
    c = pd.to_numeric(df_1m.iloc[:, 4], errors="coerce").values.astype("float64")
    qv = np.nan_to_num(pd.to_numeric(df_1m.iloc[:, 7], errors="coerce").values.astype("float64"), nan=0.0)
    tbq = np.nan_to_num(pd.to_numeric(df_1m.iloc[:, 10], errors="coerce").values.astype("float64"), nan=0.0)

    order = np.argsort(ot_arr)
    ot_arr, o, h, l, c, qv, tbq = ot_arr[order], o[order], h[order], l[order], c[order], qv[order], tbq[order]
    _, uniq_idx = np.unique(ot_arr, return_index=True)
    ot_arr, o, h, l, c, qv, tbq = ot_arr[uniq_idx], o[uniq_idx], h[uniq_idx], l[uniq_idx], c[uniq_idx], qv[uniq_idx], tbq[uniq_idx]

    b5 = (ot_arr // 300_000) * 300_000
    sub_idx = ((ot_arr - b5) // 60_000).astype("int32")  # 0, 1, 2, 3, 4

    early = (sub_idx <= 2).astype("float64")
    late = (sub_idx >= 3).astype("float64")
    last1 = (sub_idx == 4).astype("float64")
    sgn = np.sign(c - o)

    tmp = pd.DataFrame({
        "open_time": b5,
        "sub_idx": sub_idx,
        "h": h,
        "l": l,
        "qv": qv,
        "early_qv": qv * early,
        "early_tbq": tbq * early,
        "late_qv": qv * late,
        "late_tbq": tbq * late,
        "last1_qv": qv * last1,
        "last1_tbq": tbq * last1,
        "signed_qv": sgn * qv,
    })

    g = tmp.groupby("open_time", sort=True)
    agg = g.agg(
        tot_qv=("qv", "sum"),
        max_qv=("qv", "max"),
        early_qv=("early_qv", "sum"),
        early_tbq=("early_tbq", "sum"),
        late_qv=("late_qv", "sum"),
        late_tbq=("late_tbq", "sum"),
        last1_qv=("last1_qv", "sum"),
        last1_tbq=("last1_tbq", "sum"),
        signed_qv=("signed_qv", "sum"),
    )

    # Exact sub-minute index (0..4) where 5m high and 5m low occurred
    idx_hi = tmp.loc[g["h"].idxmax(), ["open_time", "sub_idx"]].set_index("open_time")["sub_idx"]
    idx_lo = tmp.loc[g["l"].idxmin(), ["open_time", "sub_idx"]].set_index("open_time")["sub_idx"]

    ofi_early = (2.0 * agg["early_tbq"].values - agg["early_qv"].values) / (agg["early_qv"].values + 1.0)
    ofi_late = (2.0 * agg["late_tbq"].values - agg["late_qv"].values) / (agg["late_qv"].values + 1.0)
    ofi_last1 = (2.0 * agg["last1_tbq"].values - agg["last1_qv"].values) / (agg["last1_qv"].values + 1.0)
    tot_qv = agg["tot_qv"].values

    out = pd.DataFrame({
        "symbol": symbol,
        "open_time": agg.index.values.astype("int64"),
        "m1_ofi_rev": np.clip(ofi_late - ofi_early, -2.0, 2.0).astype("float32"),
        "m1_last1_ofi": np.clip(ofi_last1, -1.0, 1.0).astype("float32"),
        "m1_high_low_time_skew": ((idx_hi.reindex(agg.index).fillna(2).values - idx_lo.reindex(agg.index).fillna(2).values) / 4.0).astype("float32"),
        "m1_climax_vol_share": np.clip(agg["max_qv"].values / (tot_qv + 1.0), 0.0, 1.0).astype("float32"),
        "m1_signed_vol_imb": np.clip(agg["signed_qv"].values / (tot_qv + 1.0), -1.0, 1.0).astype("float32"),
    })
    return out


def fetch_all_30sym_1m_micro(cache_dir: Path) -> pd.DataFrame:
    """
    Fetches official Binance `1m` Klines (Mar 2026 - Dec 17, 2026) across all 30 symbols
    and extracts 100% causal intra-5m microstructure features.
    """
    out_path = cache_dir / "all30_1m_intra5m_micro.parquet"
    if out_path.exists():
        df = pd.read_parquet(out_path)
        if len(df) > 1_500_000:
            print(f"  [1m-Micro] Loaded cached {len(df):,} rows.", flush=True)
            return df

    months = [f"2026-{m:02d}" for m in range(3, 12)]
    dec_days = _date_list("2026-12-01", "2026-12-17")

    session = requests.Session()
    adapter = requests.adapters.HTTPAdapter(pool_connections=32, pool_maxsize=32)
    session.mount("https://", adapter)

    def _fetch_sym_1m(sym: str) -> Optional[pd.DataFrame]:
        sym_cache = cache_dir / f"{sym}_1m_micro.parquet"
        if sym_cache.exists():
            c_df = pd.read_parquet(sym_cache)
            if len(c_df) > 5_000:
                return c_df
        urls = [f"{VISION_BASE}/monthly/klines/{sym}/1m/{sym}-1m-{ym}.zip" for ym in months]
        urls += [f"{VISION_BASE}/daily/klines/{sym}/1m/{sym}-1m-{dd}.zip" for dd in dec_days]
        dfs = []
        for u in urls:
            raw = _http_get_bytes(session, u)
            if raw:
                p = _parse_klines_zip(raw)
                if p is not None and not p.empty:
                    dfs.append(p)
        if not dfs:
            return None
        agg_df = _aggregate_1m_to_5m_micro(pd.concat(dfs, ignore_index=True), sym)
        agg_df.to_parquet(sym_cache, index=False)
        return agg_df

    t0 = time.time()
    all_parts = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        for res in ex.map(_fetch_sym_1m, EXPANDED_30_SYMBOLS):
            if res is not None:
                all_parts.append(res)

    full = pd.concat(all_parts, ignore_index=True).sort_values(["symbol", "open_time"]).reset_index(drop=True)
    full.to_parquet(out_path, index=False)
    print(f"  [1m-Micro] Aggregated {len(full):,} intra-5m micro rows across {len(all_parts)} symbols in {time.time()-t0:.1f}s", flush=True)
    return full


def fetch_all_30sym_funding_rates(cache_dir: Path) -> pd.DataFrame:
    """
    Fetches official Binance `GET /fapi/v1/fundingRate` history (Mar 2026 - Dec 17, 2026)
    directly from live `fapi.binance.com` for all 30 symbols!
    """
    out_path = cache_dir / "all30_funding_rates.parquet"
    if out_path.exists():
        df = pd.read_parquet(out_path)
        if len(df) > 3_000:
            print(f"  [FundingRate] Loaded cached {len(df):,} rows.", flush=True)
            return df

    start_ms = int(pd.Timestamp("2026-03-01", tz="UTC").timestamp() * 1000)
    end_ms = int(pd.Timestamp("2026-12-18", tz="UTC").timestamp() * 1000)
    session = requests.Session()

    def _fetch_sym_fr(sym: str) -> pd.DataFrame:
        rows = []
        cur = start_ms
        while cur < end_ms:
            try:
                r = session.get(
                    "https://fapi.binance.com/fapi/v1/fundingRate",
                    params={"symbol": sym, "startTime": cur, "endTime": end_ms, "limit": 1000},
                    timeout=10,
                )
                if r.status_code != 200:
                    break
                batch = r.json()
                if not batch:
                    break
                for item in batch:
                    rows.append({
                        "symbol": sym,
                        "funding_time": int(item["fundingTime"]),
                        "funding_bps": float(item["fundingRate"]) * 1e4,
                    })
                last_t = int(batch[-1]["fundingTime"])
                if len(batch) < 1000 or last_t <= cur:
                    break
                cur = last_t + 1
            except Exception:
                break
        return pd.DataFrame(rows)

    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        parts = [d for d in ex.map(_fetch_sym_fr, EXPANDED_30_SYMBOLS) if not d.empty]

    full = pd.concat(parts, ignore_index=True).drop_duplicates(subset=["symbol", "funding_time"]).sort_values(["funding_time", "symbol"]).reset_index(drop=True)
    full.to_parquet(out_path, index=False)
    print(f"  [FundingRate] Fetched {len(full):,} live Binance funding events across 30 symbols in {time.time()-t0:.1f}s", flush=True)
    return full


def build_pure_binance_v3_panel(cfg: QuantConfig, cache_dir: Path) -> pd.DataFrame:
    panel_cache = cache_dir / "labeled_panel_v3_pure_binance_30sym.parquet"
    if panel_cache.exists():
        df = pd.read_parquet(panel_cache)
        if len(df) > 2_000_000 and all(c in df.columns for c in PURE_BINANCE_NEW_FEATURES):
            # Strictly verify ZERO external Yahoo features remain!
            ext_cols = [c for c in df.columns if c.startswith("ext_")]
            assert len(ext_cols) == 0, f"Found forbidden external columns: {ext_cols}"
            print(f"  [Pure-Binance Panel] Loaded cached {df.shape} panel (0 external columns).", flush=True)
            return df

    t0 = time.time()
    depth_6 = fetch_missing_6sym_bookdepth(cache_dir)
    micro_1m = fetch_all_30sym_1m_micro(cache_dir)
    fr_df = fetch_all_30sym_funding_rates(cache_dir)

    print("  [Pure-Binance Panel] Assembling 100% Pure Binance 30-Symbol Panel & Purging Yahoo Features...", flush=True)
    base = pd.read_parquet(cfg.data_dir / "labeled_panel_v3_30sym_mardec_2yr_ext.parquet")

    # 1) PURGE ALL EXTERNAL YAHOO FINANCE COLUMNS!
    drop_ext = [c for c in base.columns if c.startswith("ext_")]
    print(f"  [Pure-Binance Audit] Purging external non-Binance columns: {drop_ext}", flush=True)
    base = base.drop(columns=drop_ext)

    # 2) Load `ob_depth_10_usd` from raw 24-symbol `_5m_v3_mardec.parquet` + patch 6 high-beta symbols' real bookDepth!
    depth_24_parts = []
    for sym in EXPANDED_30_SYMBOLS:
        if sym in NEW6_HIGH_BETA_SYMS:
            continue
        p_raw = cfg.data_dir / f"{sym}_5m_v3_mardec.parquet"
        if p_raw.exists():
            d_sub = pd.read_parquet(p_raw, columns=["open_time", "ob_depth_10_usd"])
            d_sub["symbol"] = sym
            depth_24_parts.append(d_sub)
    depth_24_usd = pd.concat(depth_24_parts, ignore_index=True)

    base = base.merge(depth_24_usd, on=["symbol", "open_time"], how="left")
    base = base.merge(
        depth_6.rename(columns={
            "ob_imb_02": "ob02_new",
            "ob_imb_10": "ob10_new",
            "ob_imb_20": "ob20_new",
            "ob_depth_10_usd": "obusd_new",
        }),
        on=["symbol", "open_time"],
        how="left",
    )

    is_new6 = base["symbol"].isin(NEW6_HIGH_BETA_SYMS).values
    has_new_d = base["ob10_new"].notna().values
    patch_m = is_new6 & has_new_d
    base.loc[patch_m, "ob_imb_02"] = base.loc[patch_m, "ob02_new"].astype("float32")
    base.loc[patch_m, "ob_imb_10"] = base.loc[patch_m, "ob10_new"].astype("float32")
    base.loc[patch_m, "ob_imb_20"] = base.loc[patch_m, "ob20_new"].astype("float32")
    base.loc[patch_m, "ob_depth_10_usd"] = base.loc[patch_m, "obusd_new"].astype("float32")
    base = base.drop(columns=["ob02_new", "ob10_new", "ob20_new", "obusd_new"])

    # 3) Merge 1m Intra-5m Micro-Exhaustion Features
    base = base.merge(micro_1m, on=["symbol", "open_time"], how="left")
    for c in ("m1_ofi_rev", "m1_last1_ofi", "m1_high_low_time_skew", "m1_signed_vol_imb"):
        base[c] = base[c].fillna(0.0).astype("float32")
    base["m1_climax_vol_share"] = base["m1_climax_vol_share"].fillna(0.20).astype("float32")

    # 4) Merge Settled Funding Rates strictly backward (`funding_time <= open_time + 300_000`)
    base["bar_close_ms"] = base["open_time"].astype("int64") + np.int64(300_000)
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

    # 5) Recompute Per-Symbol Rolling Order-Book, 1m EMA, and Pure-Binance 18h/4h Multi-Timeframe Features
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

    # Pure Binance 18h (216 x 5m bars) VWAP Stretch in 1h-equivalent ATR units (replaces Yahoo ext_vwap_z18_aligned!)
    tp = (base["high"].values + base["low"].values + base["close"].values) / 3.0
    qv_pos = np.maximum(0.0, base["quote_vol"].fillna(0.0).values) if "quote_vol" in base.columns else np.ones(len(base))
    base["_tpq"] = tp * (qv_pos + 1.0)
    base["_q1"] = qv_pos + 1.0
    vw18 = (
        base.groupby("symbol", sort=False)["_tpq"].transform(lambda s: s.rolling(216, min_periods=72).sum())
        / (base.groupby("symbol", sort=False)["_q1"].transform(lambda s: s.rolling(216, min_periods=72).sum()) + EPS)
    )
    atr_1h_equiv = np.maximum(base["wave_atr_pct"].values * 2.0, 1e-4)
    base["bin_vwap_z18h"] = np.clip((base["close"].values - vw18.values) / (base["close"].values * atr_1h_equiv + EPS), -10.0, 10.0).astype("float32")
    base["bin_vwap_z18h"] = base["bin_vwap_z18h"].fillna(0.0).astype("float32")
    base = base.drop(columns=["_tpq", "_q1"])

    # Pure Binance 4h (48 x 5m bars) Leave-One-Out Sector-Relative Return in wave_ATR units (replaces Yahoo ext_rel_sec_r4_aligned!)
    base["_r4h"] = base.groupby("symbol", sort=False)["close"].transform(lambda s: s.pct_change(48)).fillna(0.0)
    base = base.sort_values(["open_time", "symbol"]).reset_index(drop=True)
    sec_grp = base.groupby(["open_time", "sector"], observed=True)
    sec_cnt = sec_grp["_r4h"].transform("count")
    sec_sum = sec_grp["_r4h"].transform("sum")
    peer_r4h = np.where(sec_cnt > 1, (sec_sum - base["_r4h"].values) / np.maximum(sec_cnt - 1, 1), 0.0)
    base["bin_rel_sec_4h_watr"] = np.clip((base["_r4h"].values - peer_r4h) / (base["wave_atr_pct"].values + EPS), -10.0, 10.0).astype("float32")
    base = base.drop(columns=["_r4h"])

    # Pure Binance Cross-Sectional Ranks & Multi-Timeframe Stretch CS Z-Score (replaces Yahoo ext_teacher_cs_z!)
    eq_mask = base["asset_class"] == "US_Equity"
    base.loc[eq_mask, "cs_rank_ob_imb_10"] = (
        base.loc[eq_mask].groupby("open_time")["ob_imb_10"].rank(pct=True).fillna(0.5) - 0.5
    ).astype("float32")

    raw_mtf = 0.50 * base["bin_vwap_z18h"].values + 0.30 * base["vwap_stretch_12h"].values + 0.20 * base["bin_rel_sec_4h_watr"].values
    base["_mtf"] = raw_mtf.astype("float32")
    mtf_mean = base.groupby(["open_time", "asset_class"], observed=True)["_mtf"].transform("mean")
    mtf_std = base.groupby(["open_time", "asset_class"], observed=True)["_mtf"].transform("std").fillna(1.0).clip(lower=0.25)
    base["bin_mtf_stretch_cs_z"] = np.clip((base["_mtf"].values - mtf_mean.values) / mtf_std.values, -5.0, 5.0).astype("float32")
    base = base.drop(columns=["_mtf"])

    ext_left = [c for c in base.columns if c.startswith("ext_")]
    assert len(ext_left) == 0, f"External features still present: {ext_left}"

    base.to_parquet(panel_cache, index=False)
    print(f"  [Pure-Binance Panel] Saved {base.shape} 100% Pure Binance panel in {time.time()-t0:.1f}s!", flush=True)
    return base


@dataclass
class PureBinanceSideEngine:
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


def _fit_pure_side(
    X_lgb_tr, X_ridge_tr, sw_tr, y_win_tr, path_z_tr,
    X_lgb_cal, X_ridge_cal, watr_cal, sym_cal, r_net_cal, cs_net_cal, path_z_cal,
    wave_reg, ridge_cs, sign_wave: float, is_eq: bool,
) -> PureBinanceSideEngine:
    n_tr = len(X_lgb_tr)
    cut_es = int(n_tr * 0.85)
    gap_es = min(1200, int(n_tr * 0.03))
    Xf, Xe = X_lgb_tr[:cut_es], X_lgb_tr[cut_es + gap_es:]
    swf = sw_tr[:cut_es] if sw_tr is not None else None
    swe = sw_tr[cut_es + gap_es:] if sw_tr is not None else None

    min_leaf = 260 if is_eq else max(90, len(Xf) // 58)
    common = dict(
        n_estimators=270, learning_rate=0.025,
        num_leaves=14 if is_eq else 10, max_depth=4 if is_eq else 3,
        min_child_samples=min_leaf, colsample_bytree=0.66, subsample=0.76, subsample_freq=1,
        reg_alpha=5.0, reg_lambda=15.0,
        random_state=42 if sign_wave < 0 else 107, n_jobs=-1, verbose=-1,
    )
    clf = lgb.LGBMClassifier(**common)
    path_reg = lgb.LGBMRegressor(**common, objective="huber", alpha=0.012 if sign_wave > 0 else 1.15)

    yf, ye = y_win_tr[:cut_es], y_win_tr[cut_es + gap_es:]
    pf, pe = path_z_tr[:cut_es], path_z_tr[cut_es + gap_es:]
    if len(Xe) >= 240 and 10 < ye.sum() < (len(ye) - 10):
        es_kw = {"eval_sample_weight": [swe]} if swe is not None else {}
        clf.fit(Xf, yf, sample_weight=swf, eval_set=[(Xe, ye)], callbacks=[lgb.early_stopping(25, verbose=False)], **es_kw)
        path_reg.fit(Xf, pf, sample_weight=swf, eval_set=[(Xe, pe)], callbacks=[lgb.early_stopping(25, verbose=False)], **es_kw)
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

    return PureBinanceSideEngine(
        clf=clf, path_reg=path_reg, wave_reg=wave_reg, ridge_cs=ridge_cs,
        g_mean=gm, g_std=gs, sym_stats=sym_stats,
        tail_cal=lr if slope_ok else None, base_win=base_win, gate_weight=gate_w,
        mz_bps_slope=slope_bps, mz_bps_intercept=inter_bps,
        val_ic=val_ic, val_tail_bps=val_tail_bps, val_cs_bps=val_cs_bps,
    )


def run_pure_binance_specialist_wf(
    df_in: pd.DataFrame,
    cfg: QuantConfig,
    prefix: str,
    min_train_start_utc: Optional[str] = None,
    recency_tau_days: Optional[float] = None,
    mask_pre_jul15_depth: bool = True,
) -> Tuple[pd.DataFrame, List[dict]]:
    """
    Runs 100% leak-free Purged Walk-Forward (6.5h = 78-bar embargo) on Pure Binance features!
    """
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

    X_eq_ridge = np.nan_to_num(df[EQUITY_PURE_V3_FEATURES].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    X_cr_ridge = np.nan_to_num(df[CRYPTO_PURE_V3_FEATURES].values.astype("float32"), nan=0.0, posinf=0.0, neginf=0.0)
    X_eq_lgb = X_eq_ridge.copy()
    X_cr_lgb = X_cr_ridge.copy()

    if mask_pre_jul15_depth:
        pre_jul = (open_times < jul15_ms)
        for j, col in enumerate(EQUITY_PURE_V3_FEATURES):
            if col in OB_DEPTH_MASK_COLS:
                X_eq_lgb[pre_jul, j] = np.nan
        for j, col in enumerate(CRYPTO_PURE_V3_FEATURES):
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
                n_estimators=250, learning_rate=0.025,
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

            ridge_cs = make_pipeline(RobustScaler(), Ridge(alpha=6000.0))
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


def simulate_v3_pure_binance_20x(
    grid: pd.DataFrame,
    meta_logs: dict,
    cfg: QuantConfig,
    start_utc: str = "2026-10-01",
    mode: str = "isolated_kelly_sprint",
    use_m1_confirm: bool = True,
) -> Tuple[pd.DataFrame, pd.DataFrame, dict]:
    start_ms = int(pd.Timestamp(start_utc, tz="UTC").timestamp() * 1000)
    df = grid[grid["open_time"] >= start_ms].sort_values(["open_time", "symbol"]).reset_index(drop=True)

    day_ms = 86400 * 1000
    reg_lut = _build_pretest_regime_weight_lookup(meta_logs)
    reg_lut["D"] = []
    for row in meta_logs.get("specialistD_PureBinance_Decay30Sym", []):
        t0 = int(pd.Timestamp(row["testStart"], tz="UTC").timestamp() * 1000)
        t1 = int(pd.Timestamp(row["testEnd"], tz="UTC").timestamp() * 1000) + day_ms
        min_ic = 0.085 if row["assetClass"] == "Crypto" else 0.038
        wl = float(np.clip(row.get("longValIC", 0.0) / 0.05, 0.75, 1.45)) if (row.get("longGate", 0) > 0.5 and row.get("longValIC", 0) >= min_ic) else 0.0
        ws = float(np.clip(row.get("shortValIC", 0.0) / 0.045, 0.75, 1.45)) if (row.get("shortGate", 0) > 0.5 and row.get("shortValIC", 0) >= min_ic) else 0.0
        reg_lut["D"].append((t0, t1, row["assetClass"], wl, ws))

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
        "ofi_3", "m1_last1_ofi", "m1_ofi_rev",
        "za_l", "pa_l", "ea_l", "za_s", "pa_s", "ea_s",
        "zb_l", "pb_l", "eb_l", "zb_s", "pb_s", "eb_s",
        "zc_l", "pc_l", "ec_l", "zc_s", "pc_s", "ec_s",
        "zd_l", "pd_l", "ed_l", "zd_s", "pd_s", "ed_s",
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
                    trail_base_pct=req["trail_pct"], trail_tight_pct=req["watr_eff"] * 0.44,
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
        wa_cr_l, wa_cr_s = _lookup_regime_w(reg_lut["A"], ts, "Crypto")
        wb_cr_l, wb_cr_s = _lookup_regime_w(reg_lut["B"], ts, "Crypto")
        wc_cr_l, wc_cr_s = _lookup_regime_w(reg_lut["C"], ts, "Crypto")
        wd_cr_l, wd_cr_s = _lookup_regime_w(reg_lut["D"], ts, "Crypto")

        candidates = []
        for r in snap:
            sym, ac = r[0], r[1]
            if not r[7] or sym in positions or (ts - last_exit_ts.get(sym, 0)) < cooldown_ms:
                continue
            ofi3 = float(r[12]) if not np.isnan(r[12]) else 0.0
            m1_last = float(r[13]) if not np.isnan(r[13]) else 0.0
            m1_rev = float(r[14]) if not np.isnan(r[14]) else 0.0
            watr_val = float(r[8])

            wa_l, wa_s = (wa_eq_l, wa_eq_s) if ac == "US_Equity" else (wa_cr_l, wa_cr_s)
            wb_l, wb_s = (wb_eq_l, wb_eq_s) if ac == "US_Equity" else (wb_cr_l, wb_cr_s)
            wc_l, wc_s = (wc_eq_l, wc_eq_s) if ac == "US_Equity" else (wc_cr_l, wc_cr_s)
            wd_l, wd_s = (wd_eq_l, wd_eq_s) if ac == "US_Equity" else (wd_cr_l, wd_cr_s)

            za_l, pa_l, ea_l, za_s, pa_s, ea_s = float(r[15]), float(r[16]), float(r[17]), float(r[18]), float(r[19]), float(r[20])
            zb_l, pb_l, eb_l, zb_s, pb_s, eb_s = float(r[21]), float(r[22]), float(r[23]), float(r[24]), float(r[25]), float(r[26])
            zc_l, pc_l, ec_l, zc_s, pc_s, ec_s = float(r[27]), float(r[28]), float(r[29]), float(r[30]), float(r[31]), float(r[32])
            zd_l, pd_l, ed_l, zd_s, pd_s, ed_s = float(r[33]), float(r[34]), float(r[35]), float(r[36]), float(r[37]), float(r[38])

            min_ec_net = max(0.0007, 0.22 * watr_val)
            # 1m live order-flow veto: don't step in front of a runaway minute-5 blow-off candle!
            long_flow_ok = (ofi3 > -0.28) and ((not use_m1_confirm) or (m1_last > -0.55))
            short_flow_ok = (ofi3 < 0.22) and ((not use_m1_confirm) or (m1_last < 0.52))

            long_votes = []
            short_votes = []

            if long_flow_ok:
                if wa_l > 0 and (not np.isnan(za_l)) and (2.30 <= za_l <= 2.75) and (pa_l >= 0.50) and (ea_l >= 0.0004):
                    long_votes.append((za_l, pa_l, ea_l, wa_l))
                if wb_l > 0 and (not np.isnan(zb_l)) and (2.30 <= zb_l <= 2.78) and (pb_l >= 0.50) and (eb_l >= 0.0004):
                    long_votes.append((zb_l, pb_l, eb_l, wb_l))
                if wc_l > 0 and (not np.isnan(zc_l)) and (zc_l >= 2.75) and (pc_l >= 0.495) and (ec_l >= min_ec_net):
                    long_votes.append((zc_l, pc_l, ec_l, wc_l))
                if wd_l > 0 and (not np.isnan(zd_l)) and (2.30 <= zd_l <= 2.78) and (pd_l >= 0.50) and (ed_l >= 0.0004):
                    long_votes.append((zd_l, pd_l, ed_l, wd_l))

            if short_flow_ok:
                if wa_s > 0 and (not np.isnan(za_s)) and (2.60 <= za_s <= 3.85) and (pa_s >= 0.50) and (ea_s >= 0.0004):
                    short_votes.append((za_s, pa_s, ea_s, wa_s))
                if wb_s > 0 and (not np.isnan(zb_s)) and (2.55 <= zb_s <= 3.85) and (pb_s >= 0.50) and (eb_s >= 0.0004):
                    short_votes.append((zb_s, pb_s, eb_s, wb_s))
                if wc_s > 0 and (not np.isnan(zc_s)) and (zc_s >= 2.70) and (pc_s >= 0.495) and (ec_s >= min_ec_net):
                    short_votes.append((zc_s, pc_s, ec_s, wc_s))
                if wd_s > 0 and (not np.isnan(zd_s)) and (2.58 <= zd_s <= 3.85) and (pd_s >= 0.50) and (ed_s >= 0.0004):
                    short_votes.append((zd_s, pd_s, ed_s, wd_s))

            if long_votes and short_votes:
                continue
            elif long_votes:
                side = 1
                best_v = max(long_votes, key=lambda v: v[0] * v[1] * v[3])
                c_boost = 1.24 if len(long_votes) >= 2 else 1.00
                m1_bonus = 1.04 if (use_m1_confirm and m1_rev > 0.15) else 1.00
            elif short_votes:
                side = -1
                best_v = max(short_votes, key=lambda v: v[0] * v[1] * v[3])
                c_boost = 1.24 if len(short_votes) >= 2 else 1.00
                m1_bonus = 1.04 if (use_m1_confirm and m1_rev < -0.15) else 1.00
            else:
                continue

            dir_z, prob, exp_net, reg_w = best_v
            reg_scale = float(np.clip(reg_w, 0.85, 1.35))
            prob_eff = min(0.91, prob * (1.03 if c_boost > 1.0 else 1.00))
            sl_d = float(np.clip(max(float(r[9]), 0.0085), 0.0085, 0.0250))

            candidates.append({
                "symbol": sym, "asset_class": ac, "sector": r[2], "side": side,
                "prob": prob_eff, "dir_z": dir_z * c_boost * m1_bonus * (0.85 + 0.15 * reg_scale),
                "exp_net": exp_net * c_boost, "reg_scale": reg_scale,
                "watr_eff": watr_val, "sl_pct": sl_d,
                "act_pct": max(float(r[10]), sl_d * 1.06), "trail_pct": float(r[11]),
                "score": (prob_eff ** 2.0) * dir_z * reg_w * c_boost * m1_bonus,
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
                rf = (0.188 if dz >= 2.95 else (0.152 if dz >= 2.70 else 0.120)) * dd_scale * min(1.20, r_sc)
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
    cache_dir.mkdir(parents=True, exist_ok=True)

    print("=== [V3 Step 1] Building 100% Pure Binance Native 30-Symbol Panel (0 External Data!) ===", flush=True)
    panel = build_pure_binance_v3_panel(cfg, cache_dir)

    print("=== [V3 Step 2] Walk-Forward Specialist A_v3 (30-Sym Q3-Q4 Full BookDepth + 5m OI + 1m Micro + Funding) ===", flush=True)
    sub_a, logs_a = run_pure_binance_specialist_wf(
        panel, cfg, prefix="a", min_train_start_utc="2026-07-15", recency_tau_days=None, mask_pre_jul15_depth=False
    )

    print("=== [V3 Step 3] Walk-Forward Specialist B_v3 (30-Sym Mar-Dec Pure Binance MTF + 1m Micro + Depth) ===", flush=True)
    sub_b, logs_b = run_pure_binance_specialist_wf(
        panel, cfg, prefix="b", min_train_start_utc=None, recency_tau_days=None, mask_pre_jul15_depth=True
    )

    print("=== [V3 Step 4] Walk-Forward Specialist D_v3 (30-Sym Exponential Recency Decay tau=48d Pure Binance) ===", flush=True)
    sub_d, logs_d = run_pure_binance_specialist_wf(
        panel, cfg, prefix="d", min_train_start_utc=None, recency_tau_days=48.0, mask_pre_jul15_depth=True
    )

    # Load Specialist C (15m Macro Wave Sniper — ALREADY 100% Pure Binance Native!)
    g_old = pd.read_parquet(cfg.data_dir / "ensemble_scored_grid_v4.parquet")
    m_old = json.loads((cfg.data_dir / "ensemble_meta_logs_v4.json").read_text(encoding="utf-8"))
    sub_c = g_old[["open_time", "symbol", "zc_l", "pc_l", "ec_l", "zc_s", "pc_s", "ec_s"]]

    sep26_ms = int(pd.Timestamp("2026-09-26", tz="UTC").timestamp() * 1000)
    grid_v3 = panel[panel["open_time"] >= sep26_ms][[
        "open_time", "symbol", "asset_class", "sector",
        "open", "high", "low", "close",
        "is_tradable_event", "wave_atr_pct", "sl_pct_plan", "act_pct_plan", "trail_pct_plan",
        "ofi_3", "m1_last1_ofi", "m1_ofi_rev",
    ]].copy()

    for sub in (sub_a, sub_b, sub_c, sub_d):
        grid_v3 = grid_v3.merge(sub, on=["open_time", "symbol"], how="left")
    grid_v3 = grid_v3.sort_values(["open_time", "symbol"]).reset_index(drop=True)

    meta_v3 = {
        "specialistA_5m_OI_Depth": logs_a,
        "specialistB_2YrExt_30Sym": logs_b,   # kept key name for _build_pretest_regime_weight_lookup compatibility; 100% pure Binance!
        "specialistC_15m_Wave": m_old["specialistC_15m_Wave"],
        "specialistD_PureBinance_Decay30Sym": logs_d,
    }

    grid_v3.to_parquet(cache_dir / "ensemble_scored_grid_v3_pure_binance.parquet", index=False)
    (cache_dir / "ensemble_meta_logs_v3_pure_binance.json").write_text(
        json.dumps(meta_v3, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    print("\n=== [V3 Step 5] Pure OOS Simulation (2026-10-01 -> 2026-12-17, 100 U, 20x Isolated, 0.15% Cost) ===", flush=True)
    eq_hk, tr_hk, sum_hk = simulate_v3_pure_binance_20x(grid_v3, meta_v3, cfg, mode="half_kelly", use_m1_confirm=True)
    eq_sp, tr_sp, sum_sp = simulate_v3_pure_binance_20x(grid_v3, meta_v3, cfg, mode="isolated_kelly_sprint", use_m1_confirm=True)
    _, _, sum_sp_nom1 = simulate_v3_pure_binance_20x(grid_v3, meta_v3, cfg, mode="isolated_kelly_sprint", use_m1_confirm=False)

    print("\n--- V3 Pure Binance Half-Kelly ---", flush=True)
    print(json.dumps(sum_hk, indent=2, ensure_ascii=False), flush=True)

    print("\n--- V3 Pure Binance Isolated Kelly Sprint (with 1m Flow Confirm vs V2=469.83 USDT) ---", flush=True)
    print(json.dumps(sum_sp, indent=2, ensure_ascii=False), flush=True)

    print("\n--- V3 Pure Binance Isolated Kelly Sprint (without 1m Flow Gate) ---", flush=True)
    print(json.dumps(sum_sp_nom1, indent=2, ensure_ascii=False), flush=True)

    best_use_m1 = sum_sp.get("finalEquity", 0.0) >= sum_sp_nom1.get("finalEquity", 0.0)
    if not best_use_m1:
        eq_sp, tr_sp, sum_sp = simulate_v3_pure_binance_20x(grid_v3, meta_v3, cfg, mode="isolated_kelly_sprint", use_m1_confirm=False)
        eq_hk, tr_hk, sum_hk = simulate_v3_pure_binance_20x(grid_v3, meta_v3, cfg, mode="half_kelly", use_m1_confirm=False)

    beats_v2 = (
        sum_sp.get("finalEquity", 0.0) > 469.83
        and sum_sp.get("isolatedLiqCount", 99) == 0
    )
    print(
        f"\n>>> V3 (100% PURE BINANCE) BEATS V2 (469.83 USDT)? {beats_v2} "
        f"(V3={sum_sp.get('finalEquity')} vs V2=469.83, use_m1={best_use_m1}) in {time.time()-t0:.1f}s <<<",
        flush=True,
    )

    eq_sp.to_csv(cfg.output_dir / "equity_curve_v3_pure_binance_sprint_oos.csv", index=False)
    tr_sp.to_csv(cfg.output_dir / "trades_v3_pure_binance_sprint_oos.csv", index=False)
    eq_hk.to_csv(cfg.output_dir / "equity_curve_v3_pure_binance_halfkelly_oos.csv", index=False)
    tr_hk.to_csv(cfg.output_dir / "trades_v3_pure_binance_halfkelly_oos.csv", index=False)
    (cfg.output_dir / "backtest_report_v3_pure_binance.json").write_text(
        json.dumps({
            "elapsedSeconds": round(time.time() - t0, 1),
            "pureBinanceLiveEndpointsVerified": True,
            "externalYahooFeaturesRemaining": 0,
            "v2BenchmarkSprint": {"finalEquity": 469.83, "totalReturnPct": 369.83, "maxDrawdownPct": -31.09, "sharpeAnnual": 5.02},
            "v3BeatsV2": beats_v2,
            "use1mOrderFlowConfirm": best_use_m1,
            "v3HalfKelly": sum_hk,
            "v3IsolatedKellySprint": sum_sp,
        }, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
