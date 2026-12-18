import asyncio
from concurrent.futures import ThreadPoolExecutor
import datetime
import io
import zipfile
from typing import Dict, List, Optional, Tuple
import aiohttp
import numpy as np
import pandas as pd

from .config import QuantConfig
from .universe import BENCHMARK_ETFS

VISION_BASE = "https://data.binance.vision/data/futures/um"


def _date_list(start_date: str, end_date: str) -> List[str]:
    d0 = datetime.date.fromisoformat(start_date)
    d1 = datetime.date.fromisoformat(end_date)
    out = []
    cur = d0
    while cur <= d1:
        out.append(cur.isoformat())
        cur += datetime.timedelta(days=1)
    return out


def _parse_klines_zip(raw: bytes) -> Optional[pd.DataFrame]:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            name = [n for n in zf.namelist() if n.endswith(".csv")][0]
            with zf.open(name) as f:
                first = f.readline().decode("utf-8", errors="ignore")
                f.seek(0)
                hdr = 0 if ("open_time" in first or "open" in first.lower()) else None
                df = pd.read_csv(f, header=hdr)
                return df
    except Exception:
        return None


def _parse_metrics_zip(raw: bytes) -> Optional[pd.DataFrame]:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            name = [n for n in zf.namelist() if n.endswith(".csv")][0]
            with zf.open(name) as f:
                df = pd.read_csv(
                    f,
                    usecols=[
                        "create_time",
                        "sum_open_interest",
                        "sum_open_interest_value",
                        "sum_toptrader_long_short_ratio",
                        "count_long_short_ratio",
                        "sum_taker_long_short_vol_ratio",
                    ],
                )
        df["metrics_ts"] = pd.to_datetime(df["create_time"], utc=True).dt.as_unit("ms").astype("int64")
        return df.drop(columns=["create_time"])
    except Exception:
        return None


def _parse_bookdepth_zip(raw: bytes, day_epoch_ms: int) -> Optional[pd.DataFrame]:
    """
    Fast C-engine CSV parse + ASCII HH:MM slice aggregation to exact 5m open_time buckets.
    All snapshots inside [HH:MM .. HH:MM+4:59] occur strictly BEFORE bar close (100% causal!).
    """
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            name = [n for n in zf.namelist() if n.endswith(".csv")][0]
            with zf.open(name) as f:
                df = pd.read_csv(f, usecols=[0, 1, 3])
        df.columns = ["ts", "pct", "notional"]
        df["pct"] = pd.to_numeric(df["pct"], errors="coerce")
        df["notional"] = pd.to_numeric(df["notional"], errors="coerce")
        sub = df[df["pct"].isin([-2.0, -1.0, -0.2, 0.2, 1.0, 2.0])].dropna()
        if sub.empty:
            return None
        ts_s = sub["ts"].astype(str)
        hh = ts_s.str.slice(11, 13).astype("int64")
        mm = ts_s.str.slice(14, 16).astype("int64")
        b_idx = hh * 12 + (mm // 5)
        sub = sub.assign(b=b_idx)
        piv = sub.groupby(["b", "pct"])["notional"].last().unstack()
        for col in (-2.0, -1.0, -0.2, 0.2, 1.0, 2.0):
            if col not in piv.columns:
                piv[col] = np.nan

        eps = 1.0
        b02, a02 = piv[-0.2].values, piv[0.2].values
        b10, a10 = piv[-1.0].values, piv[1.0].values
        b20, a20 = piv[-2.0].values, piv[2.0].values

        out = pd.DataFrame({
            "open_time": np.int64(day_epoch_ms) + piv.index.values.astype("int64") * np.int64(300_000),
            "ob_imb_02": ((b02 - a02) / (b02 + a02 + eps)).astype("float32"),
            "ob_imb_10": ((b10 - a10) / (b10 + a10 + eps)).astype("float32"),
            "ob_imb_20": ((b20 - a20) / (b20 + a20 + eps)).astype("float32"),
            "ob_depth_10_usd": ((b10 + a10) * 0.5).astype("float32"),
        })
        return out
    except Exception:
        return None


async def _get_bytes(session: aiohttp.ClientSession, url: str, sem: asyncio.Semaphore) -> Optional[bytes]:
    for attempt in range(3):
        async with sem:
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=22)) as resp:
                    if resp.status == 404:
                        return None
                    resp.raise_for_status()
                    return await resp.read()
            except Exception:
                if attempt == 2:
                    return None
                await asyncio.sleep(0.4 * (attempt + 1))
    return None


async def _fetch_one_symbol_5m(
    session: aiohttp.ClientSession,
    symbol: str,
    months: Tuple[str, ...],
    dec_days: List[str],
    daily_dates: List[str],
    sem: asyncio.Semaphore,
    pool: ThreadPoolExecutor,
    data_dir,
) -> pd.DataFrame:
    cache_path = data_dir / f"{symbol}_5m_full.parquet"
    if cache_path.exists():
        cached = pd.read_parquet(cache_path)
        if len(cached) >= 25000:
            return cached

    loop = asyncio.get_running_loop()

    # 1) 5m Klines + 5m PremiumIndexKlines (monthly July..Nov + daily Dec 1..17)
    k_urls = [f"{VISION_BASE}/monthly/klines/{symbol}/5m/{symbol}-5m-{ym}.zip" for ym in months] + [
        f"{VISION_BASE}/daily/klines/{symbol}/5m/{symbol}-5m-{ds}.zip" for ds in dec_days
    ]
    p_urls = [f"{VISION_BASE}/monthly/premiumIndexKlines/{symbol}/5m/{symbol}-5m-{ym}.zip" for ym in months] + [
        f"{VISION_BASE}/daily/premiumIndexKlines/{symbol}/5m/{symbol}-5m-{ds}.zip" for ds in dec_days
    ]

    k_raws, p_raws = await asyncio.gather(
        asyncio.gather(*[_get_bytes(session, u, sem) for u in k_urls]),
        asyncio.gather(*[_get_bytes(session, u, sem) for u in p_urls]),
    )

    k_dfs = await asyncio.gather(*[
        loop.run_in_executor(pool, _parse_klines_zip, r) for r in k_raws if r is not None
    ])
    p_dfs = await asyncio.gather(*[
        loop.run_in_executor(pool, _parse_klines_zip, r) for r in p_raws if r is not None
    ])

    k_valid = [d for d in k_dfs if d is not None and not d.empty]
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
    start_cut_ms = int(pd.Timestamp(daily_dates[0], tz="UTC").timestamp() * 1000)
    df = df[df["open_time"] >= start_cut_ms].drop_duplicates(subset=["open_time"]).sort_values("open_time").reset_index(drop=True)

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

    # Skip heavy daily OI/bookDepth for SPY/QQQ benchmarks (only needed on tradable contracts + BTC/ETH/HYPE!)
    if symbol not in BENCHMARK_ETFS:
        m_urls = [f"{VISION_BASE}/daily/metrics/{symbol}/{symbol}-metrics-{ds}.zip" for ds in daily_dates]
        m_raws = await asyncio.gather(*[_get_bytes(session, u, sem) for u in m_urls])
        m_dfs = await asyncio.gather(*[
            loop.run_in_executor(pool, _parse_metrics_zip, r) for r in m_raws if r is not None
        ])
        m_valid = [d for d in m_dfs if d is not None and not d.empty]
        if m_valid:
            mdf = pd.concat(m_valid, ignore_index=True).drop_duplicates(subset=["metrics_ts"]).sort_values("metrics_ts")
            for c in [
                "sum_open_interest", "sum_open_interest_value",
                "sum_toptrader_long_short_ratio", "count_long_short_ratio",
                "sum_taker_long_short_vol_ratio",
            ]:
                mdf[c] = pd.to_numeric(mdf[c], errors="coerce").astype("float32")
            # Causal merge_asof: bar closing at open_time + 300_000 only sees metrics created <= bar close!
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
            for c in [
                "sum_open_interest", "sum_open_interest_value",
                "sum_toptrader_long_short_ratio", "count_long_short_ratio",
                "sum_taker_long_short_vol_ratio",
            ]:
                df[c] = np.nan

        # Fetch daily Order-Book Depth snapshots and aggregate to 5m
        bd_urls = [
            (ds, int(pd.Timestamp(ds, tz="UTC").timestamp() * 1000),
             f"{VISION_BASE}/daily/bookDepth/{symbol}/{symbol}-bookDepth-{ds}.zip")
            for ds in daily_dates
        ]
        bd_raws = await asyncio.gather(*[_get_bytes(session, u, sem) for _, _, u in bd_urls])
        bd_tasks = [
            loop.run_in_executor(pool, _parse_bookdepth_zip, raw, day_ms)
            for (_, day_ms, _), raw in zip(bd_urls, bd_raws)
            if raw is not None
        ]
        bd_dfs = await asyncio.gather(*bd_tasks)
        bd_valid = [d for d in bd_dfs if d is not None and not d.empty]
        if bd_valid:
            bddf = pd.concat(bd_valid, ignore_index=True).drop_duplicates(subset=["open_time"])
            df = df.merge(bddf, on="open_time", how="left")
        else:
            for c in ["ob_imb_02", "ob_imb_10", "ob_imb_20", "ob_depth_10_usd"]:
                df[c] = np.float32(0.0)
    else:
        for c in [
            "sum_open_interest", "sum_open_interest_value",
            "sum_toptrader_long_short_ratio", "count_long_short_ratio",
            "sum_taker_long_short_vol_ratio",
            "ob_imb_02", "ob_imb_10", "ob_imb_20", "ob_depth_10_usd",
        ]:
            df[c] = np.float32(0.0)

    df = df.sort_values("open_time").reset_index(drop=True)
    for c in ["ob_imb_02", "ob_imb_10", "ob_imb_20", "ob_depth_10_usd"]:
        df[c] = df[c].ffill(limit=3).fillna(0.0).astype("float32")

    df["symbol"] = symbol
    df["timestamp"] = pd.to_datetime(df["open_time"], unit="ms", utc=True)
    df.to_parquet(cache_path, index=False)
    print(f"  [Cached 5m+OI+Depth] {symbol:10s}: {len(df):6d} bars", flush=True)
    return df


async def _fetch_all_5m_async(symbols: List[str], cfg: QuantConfig) -> Dict[str, pd.DataFrame]:
    months_5m = ("2026-07", "2026-08", "2026-09", "2026-10", "2026-11")
    dec_days = [f"2026-12-{d:02d}" for d in range(1, cfg.dec_days_end + 1)]
    daily_dates = _date_list("2026-07-15", f"2026-12-{cfg.dec_days_end:02d}")

    sem = asyncio.Semaphore(96)
    connector = aiohttp.TCPConnector(limit=128)
    pool = ThreadPoolExecutor(max_workers=12)
    out: Dict[str, pd.DataFrame] = {}

    try:
        async with aiohttp.ClientSession(connector=connector) as session:
            # Process in batches of 6 symbols so memory stays lean & S3 throughput stays saturated
            for i in range(0, len(symbols), 6):
                batch_syms = symbols[i:i + 6]
                dfs = await asyncio.gather(*[
                    _fetch_one_symbol_5m(session, sym, months_5m, dec_days, daily_dates, sem, pool, cfg.data_dir)
                    for sym in batch_syms
                ])
                for sym, d in zip(batch_syms, dfs):
                    if not d.empty:
                        out[sym] = d
    finally:
        pool.shutdown(wait=False)
    return out


def fetch_historical_panel_5m(symbols: List[str], cfg: QuantConfig) -> Dict[str, pd.DataFrame]:
    return asyncio.run(_fetch_all_5m_async(symbols, cfg))
