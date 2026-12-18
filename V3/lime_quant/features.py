from typing import Dict, List
import numpy as np
import pandas as pd

from .config import QuantConfig
from .universe import SECTOR_MAP, get_asset_class

EPS = 1e-9

FEATURE_COLUMNS: List[str] = [
    # Scale & volatility regime
    "atr_pct",
    "vol_regime_24h",
    "vol_compression_4h",
    # Normalized multi-horizon returns (in ATR units)
    "ret_1_atr",
    "ret_2_atr",
    "ret_4_atr",
    "ret_8_atr",
    "ret_16_atr",
    # Turning-point & stretch indicators (Low-buy / High-sell anchors)
    "vwap_stretch_4h",
    "vwap_stretch_12h",
    "bb_zscore_20",
    "range_pos_4h",
    "range_pos_12h",
    "rsi_fast_8",
    # Candle rejection & reversal microstructure
    "upper_wick_atr",
    "lower_wick_atr",
    "body_atr",
    "reversal_hammer_score",
    # Non-lagging Taker Order Flow & Price-Flow Exhaustion Divergence
    "ofi_1",
    "ofi_2",
    "ofi_4",
    "ofi_8",
    "ofi_accel",
    "flow_price_div_4",
    "flow_price_div_2",
    # Seasonality-adjusted Volume & Whale Trade Size
    "rvol_4h",
    "tod_rvol_10d",
    "avg_trade_size_rel",
    # Perp-vs-Spot Premium Basis (Binance TradFi & Crypto native)
    "prem_bps",
    "prem_zscore_8h",
    "prem_change_30m_bps",
    "prem_stretch_interaction",
    # US Eastern Time (America/New_York DST-aware) Session Encoding
    "sin_ny_time",
    "cos_ny_time",
    "is_us_open_hour",
    "is_us_regular",
    "is_us_premarket",
    "is_us_close_hour",
    "is_weekend_or_closed",
    # Cross-Asset & Sector Lead-Lag (QQQ, SPY, BTC, Leave-One-Out Sector Peers)
    "qqq_ret_1_atr",
    "qqq_ret_4_atr",
    "qqq_ofi_2",
    "spy_ret_1_atr",
    "btc_ret_1_atr",
    "btc_ret_4_atr",
    "btc_ofi_2",
    "sector_peer_ret_1",
    "sector_peer_ret_4",
    "sector_peer_ofi_2",
    "rel_to_sector_1_atr",
    "rel_to_sector_4_atr",
    "rel_to_bench_4_atr",
    # Cross-Sectional Ranks at exact bar t
    "cs_rank_ret_4",
    "cs_rank_vwap_stretch",
    "cs_rank_ofi_2",
    "cs_rank_prem_z",
    # Static categorical encodings
    "sector_id",
    "is_crypto",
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


def _compute_single_symbol_features(df: pd.DataFrame, cfg: QuantConfig) -> pd.DataFrame:
    df = df.sort_values("open_time").reset_index(drop=True).copy()
    sym = df["symbol"].iloc[0]
    asset_cls = get_asset_class(sym)
    sector = SECTOR_MAP.get(sym, "Other")

    c = df["close"].values
    o = df["open"].values
    h = df["high"].values
    l = df["low"].values
    qv = df["quote_vol"].values
    tbq = df["taker_buy_quote"].values
    nt = df["num_trades"].values.astype("float64")

    prev_c = pd.Series(c).shift(1)
    tr = pd.concat([
        pd.Series(h - l),
        (pd.Series(h) - prev_c).abs(),
        (pd.Series(l) - prev_c).abs(),
    ], axis=1).max(axis=1)

    atr = tr.ewm(span=cfg.atr_window, adjust=False, min_periods=cfg.atr_window).mean()
    atr_pct = (atr / (pd.Series(c) + EPS)).clip(lower=1e-4)
    df["atr_pct"] = atr_pct

    atr_price = pd.Series(c) * atr_pct + EPS
    df["vol_regime_24h"] = atr_pct / (atr_pct.rolling(96, min_periods=24).median() + EPS)
    df["vol_compression_4h"] = atr_pct / (atr_pct.rolling(16, min_periods=8).mean() + EPS)

    cs = pd.Series(c)
    #Raw returns saved for cross-sectional aggregation
    df["raw_ret_1"] = cs.pct_change(1)
    df["raw_ret_4"] = cs.pct_change(4)

    for k in (1, 2, 4, 8, 16):
        df[f"ret_{k}_atr"] = cs.pct_change(k) / (atr_pct + EPS)

    # Causal Rolling VWAP stretch (4h = 16 bars, 12h = 48 bars)
    tp = pd.Series((h + l + c) / 3.0)
    qvs = pd.Series(qv)
    tp_qv = tp * qvs
    vwap_4h = tp_qv.rolling(16, min_periods=8).sum() / (qvs.rolling(16, min_periods=8).sum() + EPS)
    vwap_12h = tp_qv.rolling(48, min_periods=16).sum() / (qvs.rolling(48, min_periods=16).sum() + EPS)
    df["vwap_stretch_4h"] = (cs - vwap_4h) / atr_price
    df["vwap_stretch_12h"] = (cs - vwap_12h) / atr_price

    ma20 = cs.rolling(20, min_periods=10).mean()
    sd20 = cs.rolling(20, min_periods=10).std()
    df["bb_zscore_20"] = (cs - ma20) / (sd20 + EPS)

    hh16 = pd.Series(h).rolling(16, min_periods=8).max()
    ll16 = pd.Series(l).rolling(16, min_periods=8).min()
    df["range_pos_4h"] = (cs - ll16) / (hh16 - ll16 + EPS)

    hh48 = pd.Series(h).rolling(48, min_periods=16).max()
    ll48 = pd.Series(l).rolling(48, min_periods=16).min()
    df["range_pos_12h"] = (cs - ll48) / (hh48 - ll48 + EPS)

    # Fast 8-bar causal RSI centered to [-1, +1]
    diff = cs.diff(1)
    up = diff.clip(lower=0.0).ewm(span=8, adjust=False).mean()
    dn = (-diff.clip(upper=0.0)).ewm(span=8, adjust=False).mean()
    df["rsi_fast_8"] = (up - dn) / (up + dn + EPS)

    # Candle rejection wicks
    body_top = np.maximum(o, c)
    body_bot = np.minimum(o, c)
    df["upper_wick_atr"] = (h - body_top) / atr_price
    df["lower_wick_atr"] = (body_bot - l) / atr_price
    df["body_atr"] = (c - o) / atr_price
    df["reversal_hammer_score"] = df["lower_wick_atr"] - df["upper_wick_atr"]

    # Non-lagging Taker Order Flow Imbalance (OFI)
    tbqs = pd.Series(tbq)
    df["ofi_1"] = (2.0 * tbqs - qvs) / (qvs + EPS)
    for k in (2, 4, 8):
        sum_tbq = tbqs.rolling(k, min_periods=1).sum()
        sum_qv = qvs.rolling(k, min_periods=1).sum()
        df[f"ofi_{k}"] = (2.0 * sum_tbq - sum_qv) / (sum_qv + EPS)

    df["ofi_accel"] = df["ofi_1"] - df["ofi_4"]
    # Price-OrderFlow Divergence: positive = price stretched up without aggressive buy support
    df["flow_price_div_4"] = df["ret_4_atr"] - 2.5 * df["ofi_4"]
    df["flow_price_div_2"] = df["ret_2_atr"] - 2.0 * df["ofi_2"]

    # Relative Volume & Time-of-Day Seasonality-Adjusted RVOL (96 x 15m bars = 1 exact day)
    df["rvol_4h"] = qvs / (qvs.rolling(16, min_periods=8).median() + EPS)
    same_tod_past = pd.concat([qvs.shift(96 * d) for d in range(1, 11)], axis=1).median(axis=1)
    df["tod_rvol_10d"] = (qvs / (same_tod_past + EPS)).clip(0.0, 20.0).fillna(1.0)

    avg_ticket = qvs / (pd.Series(nt) + 1.0)
    df["avg_trade_size_rel"] = (avg_ticket / (avg_ticket.rolling(48, min_periods=12).median() + EPS)).clip(0.0, 15.0)

    # Perpetual-vs-Spot Premium Basis
    prem = df["prem_close"]
    df["prem_bps"] = prem * 1e4
    p_mean = prem.rolling(32, min_periods=12).mean()
    p_std = prem.rolling(32, min_periods=12).std()
    df["prem_zscore_8h"] = ((prem - p_mean) / (p_std + 1e-6)).clip(-8.0, 8.0)
    df["prem_change_30m_bps"] = (prem - prem.shift(2)) * 1e4
    df["prem_stretch_interaction"] = df["prem_zscore_8h"] * df["vwap_stretch_4h"]

    # Metadata
    df["asset_class"] = asset_cls
    df["sector"] = sector
    df["sector_id"] = SECTOR_TO_ID.get(sector, 7)
    df["is_crypto"] = 1.0 if asset_cls == "Crypto" else 0.0
    return df


def build_feature_panel(raw_panel: Dict[str, pd.DataFrame], cfg: QuantConfig) -> pd.DataFrame:
    """
    Constructs the unified, strictly causal multi-asset feature panel
    with DST-aware US Eastern Time sessions and cross-sectional / lead-lag features.
    """
    per_sym_dfs = []
    for sym, df in raw_panel.items():
        if len(df) < 200:
            continue
        per_sym_dfs.append(_compute_single_symbol_features(df, cfg))

    panel = pd.concat(per_sym_dfs, ignore_index=True)
    panel = panel.sort_values(["open_time", "symbol"]).reset_index(drop=True)

    # DST-aware America/New_York time encoding (computed once on unique timestamps for speed)
    uniq_ts = pd.DataFrame({"open_time": panel["open_time"].unique()})
    ny_dt = pd.to_datetime(uniq_ts["open_time"], unit="ms", utc=True).dt.tz_convert("America/New_York")
    ny_mins = ny_dt.dt.hour * 60 + ny_dt.dt.minute
    dow = ny_dt.dt.dayofweek
    is_wkday = (dow < 5)

    angle = 2.0 * np.pi * ny_mins / 1440.0
    uniq_ts["sin_ny_time"] = np.sin(angle)
    uniq_ts["cos_ny_time"] = np.cos(angle)
    uniq_ts["is_us_open_hour"] = (is_wkday & (ny_mins >= 570) & (ny_mins < 630)).astype("float32")
    uniq_ts["is_us_regular"] = (is_wkday & (ny_mins >= 570) & (ny_mins < 960)).astype("float32")
    uniq_ts["is_us_premarket"] = (is_wkday & (ny_mins >= 240) & (ny_mins < 570)).astype("float32")
    uniq_ts["is_us_close_hour"] = (is_wkday & (ny_mins >= 900) & (ny_mins < 960)).astype("float32")
    uniq_ts["is_weekend_or_closed"] = ((~is_wkday) | (ny_mins >= 1200) | (ny_mins < 240)).astype("float32")

    panel = panel.merge(uniq_ts, on="open_time", how="left")

    # Cross-Asset Anchor Benchmarks: QQQUSDT, SPYUSDT, BTCUSDT
    for ref_sym, prefix in [("QQQUSDT", "qqq"), ("SPYUSDT", "spy"), ("BTCUSDT", "btc")]:
        ref_sub = panel.loc[
            panel["symbol"] == ref_sym,
            ["open_time", "ret_1_atr", "ret_4_atr", "ofi_2", "raw_ret_4"]
        ].rename(columns={
            "ret_1_atr": f"{prefix}_ret_1_atr",
            "ret_4_atr": f"{prefix}_ret_4_atr",
            "ofi_2": f"{prefix}_ofi_2",
            "raw_ret_4": f"{prefix}_raw_ret_4",
        })
        panel = panel.merge(ref_sub, on="open_time", how="left")
        for col in [f"{prefix}_ret_1_atr", f"{prefix}_ret_4_atr", f"{prefix}_ofi_2", f"{prefix}_raw_ret_4"]:
            panel[col] = panel[col].fillna(0.0)

    # Leave-One-Out Sector Peer Aggregation at exact open_time
    sec_grp = panel.groupby(["open_time", "sector"], observed=True)
    sec_cnt = sec_grp["raw_ret_1"].transform("count")
    for src_col, out_col in [
        ("raw_ret_1", "sector_peer_ret_1"),
        ("raw_ret_4", "sector_peer_ret_4"),
        ("ofi_2", "sector_peer_ofi_2"),
    ]:
        sec_sum = sec_grp[src_col].transform("sum")
        peer_mean = np.where(sec_cnt > 1, (sec_sum - panel[src_col]) / np.maximum(sec_cnt - 1, 1), 0.0)
        panel[out_col] = np.nan_to_num(peer_mean, nan=0.0)

    panel["rel_to_sector_1_atr"] = (panel["raw_ret_1"] - panel["sector_peer_ret_1"]) / (panel["atr_pct"] + EPS)
    panel["rel_to_sector_4_atr"] = (panel["raw_ret_4"] - panel["sector_peer_ret_4"]) / (panel["atr_pct"] + EPS)

    bench_raw_4 = np.where(panel["is_crypto"] > 0.5, panel["btc_raw_ret_4"], panel["qqq_raw_ret_4"])
    panel["rel_to_bench_4_atr"] = (panel["raw_ret_4"] - bench_raw_4) / (panel["atr_pct"] + EPS)

    # Cross-sectional percentile ranks within asset class at exact open_time
    cs_grp = panel.groupby(["open_time", "asset_class"], observed=True)
    panel["cs_rank_ret_4"] = cs_grp["ret_4_atr"].rank(pct=True).fillna(0.5)
    panel["cs_rank_vwap_stretch"] = cs_grp["vwap_stretch_4h"].rank(pct=True).fillna(0.5)
    panel["cs_rank_ofi_2"] = cs_grp["ofi_2"].rank(pct=True).fillna(0.5)
    panel["cs_rank_prem_z"] = cs_grp["prem_zscore_8h"].rank(pct=True).fillna(0.5)

    # Clean infinities and clip extreme outliers causally
    for col in FEATURE_COLUMNS:
        if col not in ("sector_id", "is_crypto"):
            panel[col] = panel[col].replace([np.inf, -np.inf], np.nan).astype("float32")

    return panel
