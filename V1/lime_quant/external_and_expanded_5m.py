import asyncio
from concurrent.futures import ThreadPoolExecutor
import datetime
import io
import time
import zipfile
from typing import Dict, List, Optional, Tuple
import aiohttp
import numpy as np
import pandas as pd

from .config import QuantConfig
from .universe import BENCHMARK_ETFS, CRYPTO_CORES, SECTOR_MAP, get_asset_class
from .data_fetcher_5m import VISION_BASE, _date_list, _get_bytes, _parse_klines_zip, _parse_metrics_zip

EPS = 1e-9

# Full 30-Symbol High-Alpha Multi-Asset Universe:
# 3 Core Cryptos + 2 Benchmarks + 19 Liquid Blue Chips + 6 High-Volume High-Amplitude TradFi Movers!
EXPANDED_30_SYMBOLS: List[str] = [
    "BTCUSDT", "ETHUSDT", "HYPEUSDT",
    "QQQUSDT", "SPYUSDT",
    # 19 Core Liquid Blue-Chip US Equities
    "NVDAUSDT", "MUUSDT", "MSTRUSDT", "GOOGLUSDT", "AMDUSDT",
    "INTCUSDT", "ORCLUSDT", "MRVLUSDT", "TSLAUSDT", "AAPLUSDT",
    "METAUSDT", "AVGOUSDT", "COINUSDT", "MSFTUSDT", "AMZNUSDT",
    "PLTRUSDT", "HOODUSDT", "PANWUSDT", "BABAUSDT",
    # 6 High-Volume High-Volatility Binance TradFi Movers (previously excluded in conservative mode)
    "SNDKUSDT", "CRCLUSDT", "CRWVUSDT", "NBISUSDT", "RKLBUSDT", "BEUSDT",
]

METRIC_COLS = [
    "sum_open_interest",
    "sum_open_interest_value",
    "sum_toptrader_long_short_ratio",
    "count_long_short_ratio",
    "sum_taker_long_short_vol_ratio",
]


import requests

def _fetch_yahoo_730d_1h_sync(symbol: str) -> Optional[pd.DataFrame]:
    ticker = symbol.replace("USDT", "")
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=60m&range=730d"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    for attempt in range(3):
        try:
            resp = requests.get(url, headers=headers, timeout=12)
            if resp.status_code != 200:
                time.sleep(0.4 * (attempt + 1))
                continue
            data = resp.json()
            res = data.get("chart", {}).get("result")
            if not res:
                return None
            r0 = res[0]
            ts = r0.get("timestamp")
            q = r0.get("indicators", {}).get("quote", [{}])[0]
            if not ts or not q:
                return None
            df = pd.DataFrame({
                "ext_open_ms": np.array(ts, dtype="int64") * np.int64(1000),
                "o": pd.to_numeric(q.get("open"), errors="coerce"),
                "h": pd.to_numeric(q.get("high"), errors="coerce"),
                "l": pd.to_numeric(q.get("low"), errors="coerce"),
                "c": pd.to_numeric(q.get("close"), errors="coerce"),
                "v": np.nan_to_num(pd.to_numeric(q.get("volume"), errors="coerce"), nan=0.0),
            }).dropna(subset=["o", "h", "l", "c"])
            df = df[(df["c"] > 0) & (df["o"] > 0)].drop_duplicates(subset=["ext_open_ms"]).sort_values("ext_open_ms").reset_index(drop=True)
            # Strictly causal availability timestamp: hourly bar [t, t+1h) is ONLY available at t + 3600_000 ms!
            df["ext_avail_ms"] = df["ext_open_ms"] + np.int64(3600_000)
            df["symbol"] = symbol
            df["sector"] = SECTOR_MAP.get(symbol, "Other")
            return df
        except Exception:
            time.sleep(0.4 * (attempt + 1))
    return None


def build_external_2yr_us_equity_panel(cfg: QuantConfig) -> pd.DataFrame:
    cache_p = cfg.data_dir / "external_yahoo_2yr_1h_panel.parquet"
    if cache_p.exists():
        df = pd.read_parquet(cache_p)
        if len(df) > 50_000:
            return df

    eq_syms = [s for s in EXPANDED_30_SYMBOLS if s not in CRYPTO_CORES]
    with ThreadPoolExecutor(max_workers=8) as ex:
        raw_list = list(ex.map(_fetch_yahoo_730d_1h_sync, eq_syms))

    dfs = [d for d in raw_list if d is not None and len(d) >= 100]
    per_sym = []
    for d in dfs:
        d = d.sort_values("ext_open_ms").reset_index(drop=True).copy()
        c, h, l, o, v = d["c"], d["h"], d["l"], d["o"], d["v"]
        prev_c = c.shift(1)
        tr = pd.concat([h - l, (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
        atr1h = (tr.ewm(span=14, adjust=False, min_periods=10).mean() / (c + EPS)).clip(lower=1e-4)
        d["ext_atr1h"] = atr1h.astype("float32")
        d["ext_raw_r1"] = c.pct_change(1).fillna(0.0).astype("float32")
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

        # Forward 4-hour return from NEXT bar open (o[t+1] -> c[t+4]) for zero-leakage teacher training
        ep = o.shift(-1)
        fwd4 = (c.shift(-4) - ep) / (ep + EPS)
        d["ext_fwd4_ret"] = fwd4.astype("float32")
        per_sym.append(d)

    panel = pd.concat(per_sym, ignore_index=True).sort_values(["ext_open_ms", "symbol"]).reset_index(drop=True)

    # Benchmark & Sector relative features across 2 years
    for ref_sym, pref in [("QQQUSDT", "qqq"), ("SPYUSDT", "spy")]:
        rsub = panel.loc[panel["symbol"] == ref_sym, ["ext_open_ms", "ext_raw_r4", "ext_r1_atr"]].rename(
            columns={"ext_raw_r4": f"ext_{pref}_r4", "ext_r1_atr": f"ext_{pref}_r1_atr"}
        )
        panel = panel.merge(rsub, on="ext_open_ms", how="left")
        panel[f"ext_{pref}_r4"] = panel[f"ext_{pref}_r4"].fillna(0.0).astype("float32")
        panel[f"ext_{pref}_r1_atr"] = panel[f"ext_{pref}_r1_atr"].fillna(0.0).astype("float32")

    sgrp = panel.groupby(["ext_open_ms", "sector"], observed=True)
    scnt = sgrp["ext_raw_r4"].transform("count")
    ssum = sgrp["ext_raw_r4"].transform("sum")
    peer_r4 = np.where(scnt > 1, (ssum - panel["ext_raw_r4"]) / np.maximum(scnt - 1, 1), 0.0)
    panel["ext_rel_sec_r4"] = ((panel["ext_raw_r4"] - peer_r4) / (panel["ext_atr1h"] + EPS)).clip(-10, 10).astype("float32")
    panel["ext_rel_qqq_r4"] = ((panel["ext_raw_r4"] - panel["ext_qqq_r4"]) / (panel["ext_atr1h"] + EPS)).clip(-10, 10).astype("float32")

    cgrp = panel.groupby("ext_open_ms", observed=True)
    panel["ext_cs_rank_r4"] = cgrp["ext_r4_atr"].rank(pct=True).fillna(0.5).astype("float32")
    panel["ext_cs_rank_vwap6"] = cgrp["ext_vwap_z6"].rank(pct=True).fillna(0.5).astype("float32")

    med_fwd4 = cgrp["ext_fwd4_ret"].transform("median")
    panel["ext_fwd4_cs_z"] = np.clip((panel["ext_fwd4_ret"] - med_fwd4) / np.clip(panel["ext_atr1h"], 0.004, 0.05), -4.5, 4.5).astype("float32")

    panel.to_parquet(cache_p, index=False)
    print(f"[External 2-Yr Intraday Panel] Cached {len(panel):,} hourly rows across {panel['symbol'].nunique()} US tickers!", flush=True)
    return panel


async def _extend_or_fetch_symbol_5m_mar_dec(
    session: aiohttp.ClientSession,
    symbol: str,
    sem: asyncio.Semaphore,
    pool: ThreadPoolExecutor,
    data_dir,
) -> pd.DataFrame:
    v3_cache = data_dir / f"{symbol}_5m_v3_mardec.parquet"
    if v3_cache.exists():
        d = pd.read_parquet(v3_cache)
        if len(d) >= 35_000:
            return d

    loop = asyncio.get_running_loop()
    old_cache = data_dir / f"{symbol}_5m_full.parquet"
    has_old = old_cache.exists()

    if has_old:
        old_df = pd.read_parquet(old_cache).sort_values("open_time").reset_index(drop=True)
        min_old_ts = int(old_df["open_time"].min())
        # Only need March..July 2026 monthly klines/premium + daily metrics before Jul 15!
        months_need = ("2026-03", "2026-04", "2026-05", "2026-06", "2026-07")
        dec_days = []
        metric_dates = _date_list("2026-03-01", "2026-07-14")
    else:
        old_df = None
        min_old_ts = 9999999999999
        months_need = ("2026-03", "2026-04", "2026-05", "2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11")
        dec_days = [f"2026-12-{d:02d}" for d in range(1, 18)]
        metric_dates = _date_list("2026-03-01", "2026-12-17")

    k_urls = [f"{VISION_BASE}/monthly/klines/{symbol}/5m/{symbol}-5m-{ym}.zip" for ym in months_need] + [
        f"{VISION_BASE}/daily/klines/{symbol}/5m/{symbol}-5m-{ds}.zip" for ds in dec_days
    ]
    p_urls = [f"{VISION_BASE}/monthly/premiumIndexKlines/{symbol}/5m/{symbol}-5m-{ym}.zip" for ym in months_need] + [
        f"{VISION_BASE}/daily/premiumIndexKlines/{symbol}/5m/{symbol}-5m-{ds}.zip" for ds in dec_days
    ]

    k_raws, p_raws = await asyncio.gather(
        asyncio.gather(*[_get_bytes(session, u, sem) for u in k_urls]),
        asyncio.gather(*[_get_bytes(session, u, sem) for u in p_urls]),
    )
    k_dfs = await asyncio.gather(*[loop.run_in_executor(pool, _parse_klines_zip, r) for r in k_raws if r is not None])
    p_dfs = await asyncio.gather(*[loop.run_in_executor(pool, _parse_klines_zip, r) for r in p_raws if r is not None])

    k_valid = [d for d in k_dfs if d is not None and not d.empty]
    if not k_valid and old_df is not None:
        old_df.to_parquet(v3_cache, index=False)
        return old_df
    if not k_valid:
        return pd.DataFrame()

    cols = [
        "open_time", "open", "high", "low", "close", "volume",
        "close_time", "quote_vol", "num_trades",
        "taker_buy_base", "taker_buy_quote", "ignore",
    ]
    norm_k = []
    for d in k_valid:
        d = d.iloc[:, :12].copy()
        d.columns = cols
        norm_k.append(d)
    df = pd.concat(norm_k, ignore_index=True).drop(columns=["ignore"])
    df["open_time"] = pd.to_numeric(df["open_time"], errors="coerce")
    df = df.dropna(subset=["open_time"])
    df["open_time"] = df["open_time"].astype("int64")
    if has_old:
        df = df[df["open_time"] < min_old_ts]
    df = df.drop_duplicates(subset=["open_time"]).sort_values("open_time").reset_index(drop=True)

    if not df.empty:
        for c in ["open", "high", "low", "close", "volume", "quote_vol", "taker_buy_base", "taker_buy_quote"]:
            df[c] = pd.to_numeric(df[c], errors="coerce").astype("float64")
        df["num_trades"] = pd.to_numeric(df["num_trades"], errors="coerce").fillna(0).astype("int64")

        p_valid = [d for d in p_dfs if d is not None and not d.empty]
        if p_valid:
            norm_p = []
            for d in p_valid:
                d = d.iloc[:, :5].copy()
                d.columns = ["open_time", "prem_open", "prem_high", "prem_low", "prem_close"]
                norm_p.append(d)
            pdf = pd.concat(norm_p, ignore_index=True)
            pdf["open_time"] = pd.to_numeric(pdf["open_time"], errors="coerce")
            pdf = pdf.dropna(subset=["open_time"])
            pdf["open_time"] = pdf["open_time"].astype("int64")
            pdf = pdf.drop_duplicates(subset=["open_time"])
            pdf["prem_close"] = pd.to_numeric(pdf["prem_close"], errors="coerce").astype("float32")
            df = df.merge(pdf[["open_time", "prem_close"]], on="open_time", how="left")
        else:
            df["prem_close"] = np.float32(0.0)
        df["prem_close"] = df["prem_close"].ffill().fillna(0.0).astype("float32")

        if symbol not in BENCHMARK_ETFS:
            min_df_dt = pd.to_datetime(df["open_time"].min(), unit="ms", utc=True).strftime("%Y-%m-%d")
            eff_dates = [ds for ds in metric_dates if ds >= min_df_dt]
            m_urls = [f"{VISION_BASE}/daily/metrics/{symbol}/{symbol}-metrics-{ds}.zip" for ds in eff_dates]
            m_raws = await asyncio.gather(*[_get_bytes(session, u, sem) for u in m_urls])
            m_dfs = await asyncio.gather(*[loop.run_in_executor(pool, _parse_metrics_zip, r) for r in m_raws if r is not None])
            m_valid = [d for d in m_dfs if d is not None and not d.empty]
            if m_valid:
                mdf = pd.concat(m_valid, ignore_index=True).drop_duplicates(subset=["metrics_ts"]).sort_values("metrics_ts")
                for c in METRIC_COLS:
                    mdf[c] = pd.to_numeric(mdf[c], errors="coerce").astype("float32")
                df["bar_close_ms"] = df["open_time"] + np.int64(300_000)
                df = pd.merge_asof(
                    df.sort_values("bar_close_ms"),
                    mdf.sort_values("metrics_ts"),
                    left_on="bar_close_ms",
                    right_on="metrics_ts",
                    direction="backward",
                    tolerance=np.int64(3600_000),
                ).drop(columns=["bar_close_ms", "metrics_ts"])
            else:
                for c in METRIC_COLS:
                    df[c] = np.nan
        else:
            for c in METRIC_COLS:
                df[c] = np.float32(0.0)

        for c in ["ob_imb_02", "ob_imb_10", "ob_imb_20", "ob_depth_10_usd"]:
            df[c] = np.nan
        df["symbol"] = symbol
        df["timestamp"] = pd.to_datetime(df["open_time"], unit="ms", utc=True)

    if old_df is not None and not df.empty:
        full_df = pd.concat([df, old_df], ignore_index=True).drop_duplicates(subset=["open_time"]).sort_values("open_time").reset_index(drop=True)
    elif old_df is not None:
        full_df = old_df
    else:
        full_df = df.sort_values("open_time").reset_index(drop=True)

    full_df.to_parquet(v3_cache, index=False)
    print(f"  [v3 Mar-Dec 5m] {symbol:10s}: {len(full_df):6d} bars ({pd.to_datetime(full_df['open_time'].min(), unit='ms').strftime('%Y-%m-%d')} -> Dec 17)", flush=True)
    return full_df


def fetch_all_expanded_30_5m(cfg: QuantConfig) -> Dict[str, pd.DataFrame]:
    async def _run():
        sem = asyncio.Semaphore(140)
        connector = aiohttp.TCPConnector(limit=160)
        pool = ThreadPoolExecutor(max_workers=12)
        out = {}
        try:
            async with aiohttp.ClientSession(connector=connector) as session:
                for i in range(0, len(EXPANDED_30_SYMBOLS), 8):
                    batch = EXPANDED_30_SYMBOLS[i:i + 8]
                    res = await asyncio.gather(*[
                        _extend_or_fetch_symbol_5m_mar_dec(session, s, sem, pool, cfg.data_dir)
                        for s in batch
                    ])
                    for s, d in zip(batch, res):
                        if not d.empty:
                            out[s] = d
        finally:
            pool.shutdown(wait=False)
        return out

    return asyncio.run(_run())


if __name__ == "__main__":
    t0 = time.time()
    cfg = QuantConfig()
    print("=== Step 1: Fetching 2-Year External Intraday (60m) US Stock Dataset from Yahoo Finance ===", flush=True)
    ext_df = build_external_2yr_us_equity_panel(cfg)
    print(f"External 2-Yr Panel ready: {ext_df.shape} in {time.time()-t0:.1f}s\n", flush=True)

    print("=== Step 2: Extending Binance Native 5m + OI Dataset Back to March 2026 Across 30 Symbols (Incl. High-Beta Movers) ===", flush=True)
    raw_30 = fetch_all_expanded_30_5m(cfg)
    tot_bars = sum(len(v) for v in raw_30.values())
    print(f"Completed 30-symbol Mar-Dec 5m fetch: {len(raw_30)} symbols, {tot_bars:,} total 5m bars in {time.time()-t0:.1f}s!", flush=True)
