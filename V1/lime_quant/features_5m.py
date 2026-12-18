from typing import Dict, List
import numpy as np
import pandas as pd

from .config import QuantConfig
from .universe import SECTOR_MAP, get_asset_class

EPS = 1e-9

EQUITY_5M_FEATURES: List[str] = [
    # Volatility regime (dimensionless ratios only — no raw atr scale leak!)
    "vol_regime_24h", "vol_compression_2h",
    # Multi-horizon wave-ATR normalized returns (5m, 15m, 30m, 1h, 2h, 4h)
    "ret_1_watr", "ret_3_watr", "ret_6_watr", "ret_12_watr", "ret_24_watr", "ret_48_watr",
    # Turning-point & VWAP / Bollinger / Range stretch (1h, 4h, 12h)
    "vwap_stretch_1h", "vwap_stretch_4h", "vwap_stretch_12h",
    "bb_zscore_3h", "range_pos_1h", "range_pos_4h", "range_pos_12h", "rsi_fast_12",
    # 5m Candle rejection wicks & hammer/shooting-star reversal
    "upper_wick_watr", "lower_wick_watr", "body_watr", "reversal_wick_score",
    # Non-lagging 5m Taker Order Flow Imbalance & Price-Flow Exhaustion Divergence
    "ofi_1", "ofi_3", "ofi_6", "ofi_12", "ofi_24", "ofi_accel_3_12",
    "flow_price_div_1h", "flow_price_div_30m",
    # Seasonality-adjusted 5m RVOL (288 bars = exact 24h) & Whale Ticket Size
    "rvol_2h", "tod_rvol_7d", "avg_trade_size_rel",
    # Perpetual-vs-Spot Premium Basis
    "prem_bps", "prem_zscore_6h", "prem_change_15m_bps", "prem_stretch_interaction",
    # NEW: 5m Open Interest (OI) Liquidation Exhaustion & Smart-Money vs Retail L/S
    "oi_chg_15m", "oi_chg_1h", "oi_chg_4h",
    "oi_liq_exhaustion_15m", "oi_liq_exhaustion_1h", "oi_flow_coiling_1h",
    "smart_vs_retail_ls", "smart_retail_z_8h", "toptrader_ls_chg_1h", "metrics_taker_ls_z",
    # NEW: 5m Order-Book Depth Walls (±0.2%, ±1.0%, ±2.0%)
    "ob_imb_02", "ob_imb_10", "ob_imb_20",
    "ob_imb_02_ema3", "ob_imb_10_ema6", "ob_slope_near_far", "ob_support_stretch_score",
    # DST-aware America/New_York Session Encoding
    "sin_ny_time", "cos_ny_time", "is_us_open_hour", "is_us_regular", "is_us_premarket",
    # Cross-Asset & Leave-One-Out Sector Peer Lead-Lag (QQQ, SPY, BTC, Sector)
    "qqq_ret_3_watr", "qqq_ret_12_watr", "qqq_ofi_6", "spy_ret_3_watr",
    "btc_ret_3_watr", "btc_ret_12_watr", "btc_ofi_6",
    "sector_peer_ret_3", "sector_peer_ret_12", "sector_peer_ofi_6",
    "rel_to_sector_3_watr", "rel_to_sector_12_watr", "rel_to_bench_12_watr",
    # Cross-Sectional Ranks at exact 5m bar t
    "cs_rank_ret_12", "cs_rank_vwap_stretch_4h", "cs_rank_ofi_6",
    "cs_rank_ob_imb_10", "cs_rank_oi_chg_1h", "cs_rank_prem_z", "cs_rank_smart_vs_retail",
    "sector_id",
]

CRYPTO_5M_FEATURES: List[str] = [
    f for f in EQUITY_5M_FEATURES
    if f not in (
        "sin_ny_time", "cos_ny_time", "is_us_open_hour", "is_us_regular", "is_us_premarket",
        "qqq_ret_3_watr", "qqq_ret_12_watr", "qqq_ofi_6", "spy_ret_3_watr", "sector_id",
    )
]

SECTOR_TO_ID = {
    "Crypto_Major": 0,
    "Benchmark": 1,
    "BigTech": 2,
    "Semis_AI": 3,
    "Cloud_Software": 4,
    "Fintech_Crypto": 5,
    "Energy_Space_Bio": 6,
    "Other": 7,
}


def _compute_single_symbol_5m(df: pd.DataFrame) -> pd.DataFrame:
    df = df.sort_values("open_time").reset_index(drop=True).copy()
    sym = df["symbol"].iloc[0]
    asset_cls = get_asset_class(sym)
    sector = SECTOR_MAP.get(sym, "Other")

    c = df["close"].values.astype("float64")
    o = df["open"].values.astype("float64")
    h = df["high"].values.astype("float64")
    l = df["low"].values.astype("float64")
    qv = df["quote_vol"].values.astype("float64")
    tbq = df["taker_buy_quote"].values.astype("float64")
    nt = df["num_trades"].values.astype("float64")

    cs = pd.Series(c)
    hs = pd.Series(h)
    ls = pd.Series(l)
    qvs = pd.Series(qv)
    tbqs = pd.Series(tbq)

    prev_c = cs.shift(1)
    tr = pd.concat([hs - ls, (hs - prev_c).abs(), (ls - prev_c).abs()], axis=1).max(axis=1)
    atr_5m = tr.ewm(span=18, adjust=False, min_periods=14).mean() / (cs + EPS)
    # Wave ATR (15m-equivalent structural volatility unit = sqrt(3) * smoothed 5m ATR)
    wave_atr = (atr_5m.ewm(span=12, adjust=False).mean() * np.sqrt(3.0)).clip(lower=1e-4)
    df["atr_5m_pct"] = atr_5m.astype("float32")
    df["wave_atr_pct"] = wave_atr.astype("float32")

    watr_px = cs * wave_atr + EPS
    df["vol_regime_24h"] = (wave_atr / (wave_atr.rolling(288, min_periods=72).median() + EPS)).astype("float32")
    df["vol_compression_2h"] = (atr_5m / (atr_5m.rolling(24, min_periods=12).mean() + EPS)).astype("float32")

    df["raw_ret_3"] = cs.pct_change(3).fillna(0.0).astype("float32")
    df["raw_ret_12"] = cs.pct_change(12).fillna(0.0).astype("float32")

    for k in (1, 3, 6, 12, 24, 48):
        df[f"ret_{k}_watr"] = (cs.pct_change(k) / (wave_atr + EPS)).astype("float32")

    # Causal Rolling VWAP stretch (1h=12, 4h=48, 12h=144)
    tp = pd.Series((h + l + c) / 3.0)
    tp_qv = tp * qvs
    for lbl, win in [("1h", 12), ("4h", 48), ("12h", 144)]:
        vw = tp_qv.rolling(win, min_periods=win // 2).sum() / (qvs.rolling(win, min_periods=win // 2).sum() + EPS)
        df[f"vwap_stretch_{lbl}"] = ((cs - vw) / watr_px).astype("float32")
        hh_w = hs.rolling(win, min_periods=win // 2).max()
        ll_w = ls.rolling(win, min_periods=win // 2).min()
        df[f"range_pos_{lbl}"] = ((cs - ll_w) / (hh_w - ll_w + EPS)).astype("float32")

    ma36 = cs.rolling(36, min_periods=18).mean()
    sd36 = cs.rolling(36, min_periods=18).std()
    df["bb_zscore_3h"] = ((cs - ma36) / (sd36 + EPS)).astype("float32")

    diff = cs.diff(1)
    up = diff.clip(lower=0.0).ewm(span=12, adjust=False).mean()
    dn = (-diff.clip(upper=0.0)).ewm(span=12, adjust=False).mean()
    df["rsi_fast_12"] = ((up - dn) / (up + dn + EPS)).astype("float32")

    body_top = np.maximum(o, c)
    body_bot = np.minimum(o, c)
    df["upper_wick_watr"] = ((h - body_top) / watr_px).astype("float32")
    df["lower_wick_watr"] = ((body_bot - l) / watr_px).astype("float32")
    df["body_watr"] = ((c - o) / watr_px).astype("float32")
    df["reversal_wick_score"] = (df["lower_wick_watr"] - df["upper_wick_watr"]).astype("float32")

    # Non-lagging 5m Taker Order Flow Imbalance
    df["ofi_1"] = ((2.0 * tbqs - qvs) / (qvs + EPS)).astype("float32")
    for k in (3, 6, 12, 24):
        st = tbqs.rolling(k, min_periods=1).sum()
        sq = qvs.rolling(k, min_periods=1).sum()
        df[f"ofi_{k}"] = ((2.0 * st - sq) / (sq + EPS)).astype("float32")
    df["ofi_accel_3_12"] = (df["ofi_3"] - df["ofi_12"]).astype("float32")
    df["flow_price_div_1h"] = (df["ret_12_watr"] - 2.5 * df["ofi_12"]).astype("float32")
    df["flow_price_div_30m"] = (df["ret_6_watr"] - 2.0 * df["ofi_6"]).astype("float32")

    # Seasonality-adjusted 5m RVOL (288 x 5m bars = 1 exact day)
    df["rvol_2h"] = (qvs / (qvs.rolling(24, min_periods=12).median() + EPS)).clip(0.0, 20.0).astype("float32")
    same_tod = pd.concat([qvs.shift(288 * d) for d in range(1, 8)], axis=1).median(axis=1)
    df["tod_rvol_7d"] = (qvs / (same_tod + EPS)).clip(0.0, 20.0).fillna(1.0).astype("float32")
    avg_tkt = qvs / (pd.Series(nt) + 1.0)
    df["avg_trade_size_rel"] = (avg_tkt / (avg_tkt.rolling(72, min_periods=18).median() + EPS)).clip(0.0, 15.0).astype("float32")

    # Perp-Spot Premium Basis
    prem = df["prem_close"].astype("float64")
    df["prem_bps"] = (prem * 1e4).astype("float32")
    pm = prem.rolling(72, min_periods=24).mean()
    ps = prem.rolling(72, min_periods=24).std()
    df["prem_zscore_6h"] = ((prem - pm) / (ps + 1e-6)).clip(-8.0, 8.0).astype("float32")
    df["prem_change_15m_bps"] = ((prem - prem.shift(3)) * 1e4).astype("float32")
    df["prem_stretch_interaction"] = (df["prem_zscore_6h"] * df["vwap_stretch_4h"]).astype("float32")

    # NEW: 5m Open Interest (OI) Liquidation Exhaustion & Smart-Money vs Retail L/S
    oi = pd.to_numeric(df["sum_open_interest"], errors="coerce").ffill().fillna(0.0)
    oi_pos = oi.where(oi > 0, np.nan)
    df["oi_chg_15m"] = oi_pos.pct_change(3).clip(-0.25, 0.25).fillna(0.0).astype("float32")
    df["oi_chg_1h"] = oi_pos.pct_change(12).clip(-0.35, 0.35).fillna(0.0).astype("float32")
    df["oi_chg_4h"] = oi_pos.pct_change(48).clip(-0.50, 0.50).fillna(0.0).astype("float32")

    # Positive when price moved strongly AND OI flushed (forced liquidations exhausted!)
    df["oi_liq_exhaustion_15m"] = (-df["oi_chg_15m"] * df["ret_3_watr"] * 10.0).clip(-10.0, 10.0).astype("float32")
    df["oi_liq_exhaustion_1h"] = (-df["oi_chg_1h"] * df["ret_12_watr"] * 10.0).clip(-10.0, 10.0).astype("float32")
    df["oi_flow_coiling_1h"] = (df["oi_chg_1h"] * (-df["ofi_12"]) * 10.0).clip(-10.0, 10.0).astype("float32")

    top_ls = pd.to_numeric(df["sum_toptrader_long_short_ratio"], errors="coerce").ffill().clip(lower=0.05).fillna(1.0)
    cnt_ls = pd.to_numeric(df["count_long_short_ratio"], errors="coerce").ffill().clip(lower=0.05).fillna(1.0)
    tkr_ls = pd.to_numeric(df["sum_taker_long_short_vol_ratio"], errors="coerce").ffill().clip(lower=0.05).fillna(1.0)

    sm_ret = np.log(top_ls) - np.log(cnt_ls)
    df["smart_vs_retail_ls"] = sm_ret.clip(-4.0, 4.0).astype("float32")
    sm_m = sm_ret.rolling(96, min_periods=24).mean()
    sm_s = sm_ret.rolling(96, min_periods=24).std()
    df["smart_retail_z_8h"] = ((sm_ret - sm_m) / (sm_s + 1e-5)).clip(-6.0, 6.0).fillna(0.0).astype("float32")
    df["toptrader_ls_chg_1h"] = (np.log(top_ls) - np.log(top_ls.shift(12))).clip(-1.5, 1.5).fillna(0.0).astype("float32")
    df["metrics_taker_ls_z"] = np.log(tkr_ls).clip(-3.0, 3.0).fillna(0.0).astype("float32")

    # NEW: 5m Order-Book Depth Walls (±0.2%, ±1.0%, ±2.0%)
    ob02 = pd.Series(df["ob_imb_02"].values, dtype="float64").fillna(0.0)
    ob10 = pd.Series(df["ob_imb_10"].values, dtype="float64").fillna(0.0)
    ob20 = pd.Series(df["ob_imb_20"].values, dtype="float64").fillna(0.0)
    df["ob_imb_02_ema3"] = ob02.ewm(span=3, adjust=False).mean().astype("float32")
    df["ob_imb_10_ema6"] = ob10.ewm(span=6, adjust=False).mean().astype("float32")
    df["ob_slope_near_far"] = (ob02 - ob20).astype("float32")
    df["ob_support_stretch_score"] = (df["ob_imb_10_ema6"] - 0.35 * df["vwap_stretch_4h"]).astype("float32")

    # Drop raw non-feature metrics columns to keep RAM compact across 1.08M rows
    drop_raw = [
        c for c in [
            "volume", "close_time", "taker_buy_base", "taker_buy_quote", "num_trades",
            "sum_open_interest", "sum_open_interest_value",
            "sum_toptrader_long_short_ratio", "count_long_short_ratio",
            "sum_taker_long_short_vol_ratio", "ob_depth_10_usd",
        ] if c in df.columns
    ]
    df = df.drop(columns=drop_raw)

    df["asset_class"] = asset_cls
    df["sector"] = sector
    df["sector_id"] = np.int32(SECTOR_TO_ID.get(sector, 7))
    df["is_crypto"] = np.float32(1.0 if asset_cls == "Crypto" else 0.0)
    return df


def build_feature_panel_5m(raw_panel: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    per_sym = [_compute_single_symbol_5m(df) for df in raw_panel.values() if len(df) >= 500]
    panel = pd.concat(per_sym, ignore_index=True)
    panel = panel.sort_values(["open_time", "symbol"]).reset_index(drop=True)

    # DST-aware America/New_York Session Encoding
    uniq_ts = pd.DataFrame({"open_time": panel["open_time"].unique()})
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

    panel = panel.merge(uniq_ts, on="open_time", how="left")

    # Cross-Asset Anchor Benchmarks (QQQ, SPY, BTC)
    for ref_sym, prefix in [("QQQUSDT", "qqq"), ("SPYUSDT", "spy"), ("BTCUSDT", "btc")]:
        ref_sub = panel.loc[
            panel["symbol"] == ref_sym,
            ["open_time", "ret_3_watr", "ret_12_watr", "ofi_6", "raw_ret_12"],
        ].rename(columns={
            "ret_3_watr": f"{prefix}_ret_3_watr",
            "ret_12_watr": f"{prefix}_ret_12_watr",
            "ofi_6": f"{prefix}_ofi_6",
            "raw_ret_12": f"{prefix}_raw_ret_12",
        })
        panel = panel.merge(ref_sub, on="open_time", how="left")
        for col in [f"{prefix}_ret_3_watr", f"{prefix}_ret_12_watr", f"{prefix}_ofi_6", f"{prefix}_raw_ret_12"]:
            panel[col] = panel[col].fillna(0.0).astype("float32")

    # Leave-One-Out Sector Peer Lead-Lag
    sec_grp = panel.groupby(["open_time", "sector"], observed=True)
    sec_cnt = sec_grp["raw_ret_3"].transform("count")
    for src_col, out_col in [
        ("raw_ret_3", "sector_peer_ret_3"),
        ("raw_ret_12", "sector_peer_ret_12"),
        ("ofi_6", "sector_peer_ofi_6"),
    ]:
        sec_sum = sec_grp[src_col].transform("sum")
        peer_mean = np.where(sec_cnt > 1, (sec_sum - panel[src_col]) / np.maximum(sec_cnt - 1, 1), 0.0)
        panel[out_col] = np.nan_to_num(peer_mean, nan=0.0).astype("float32")

    panel["rel_to_sector_3_watr"] = ((panel["raw_ret_3"] - panel["sector_peer_ret_3"]) / (panel["wave_atr_pct"] + EPS)).astype("float32")
    panel["rel_to_sector_12_watr"] = ((panel["raw_ret_12"] - panel["sector_peer_ret_12"]) / (panel["wave_atr_pct"] + EPS)).astype("float32")
    bench_r12 = np.where(panel["is_crypto"] > 0.5, panel["btc_raw_ret_12"], panel["qqq_raw_ret_12"])
    panel["rel_to_bench_12_watr"] = ((panel["raw_ret_12"] - bench_r12) / (panel["wave_atr_pct"] + EPS)).astype("float32")

    # Cross-Sectional Ranks at exact 5m timestamp
    cs_grp = panel.groupby(["open_time", "asset_class"], observed=True)
    panel["cs_rank_ret_12"] = cs_grp["ret_12_watr"].rank(pct=True).fillna(0.5).astype("float32")
    panel["cs_rank_vwap_stretch_4h"] = cs_grp["vwap_stretch_4h"].rank(pct=True).fillna(0.5).astype("float32")
    panel["cs_rank_ofi_6"] = cs_grp["ofi_6"].rank(pct=True).fillna(0.5).astype("float32")
    panel["cs_rank_ob_imb_10"] = cs_grp["ob_imb_10_ema6"].rank(pct=True).fillna(0.5).astype("float32")
    panel["cs_rank_oi_chg_1h"] = cs_grp["oi_chg_1h"].rank(pct=True).fillna(0.5).astype("float32")
    panel["cs_rank_prem_z"] = cs_grp["prem_zscore_6h"].rank(pct=True).fillna(0.5).astype("float32")
    panel["cs_rank_smart_vs_retail"] = cs_grp["smart_vs_retail_ls"].rank(pct=True).fillna(0.5).astype("float32")

    for col in EQUITY_5M_FEATURES:
        if col != "sector_id":
            panel[col] = panel[col].replace([np.inf, -np.inf], np.nan).fillna(0.0).astype("float32")
    return panel
