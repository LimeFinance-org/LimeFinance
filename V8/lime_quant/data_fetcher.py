import asyncio
import io
import zipfile
from typing import Dict, List, Optional
import aiohttp
import pandas as pd

from .config import QuantConfig

VISION_BASE = "https://data.binance.vision/data/futures/um"


async def _download_vision_zip_csv(
    session: aiohttp.ClientSession,
    url: str,
    sem: asyncio.Semaphore,
) -> Optional[pd.DataFrame]:
    for attempt in range(3):
        async with sem:
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=25)) as resp:
                    if resp.status == 404:
                        return None
                    resp.raise_for_status()
                    raw = await resp.read()
            except Exception:
                if attempt == 2:
                    return None
                await asyncio.sleep(0.5 * (attempt + 1))
                continue

        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                csv_name = [n for n in zf.namelist() if n.endswith(".csv")][0]
                with zf.open(csv_name) as f:
                    first_line = f.readline().decode("utf-8", errors="ignore")
                    f.seek(0)
                    has_header = "open_time" in first_line or "open" in first_line.lower()
                    df = pd.read_csv(f, header=0 if has_header else None)
                    return df
        except Exception:
            return None
    return None


def _build_vision_urls(kind: str, symbol: str, interval: str, cfg: QuantConfig) -> List[str]:
    urls = []
    for ym in cfg.months_to_fetch:
        urls.append(f"{VISION_BASE}/monthly/{kind}/{symbol}/{interval}/{symbol}-{interval}-{ym}.zip")
    for day in range(1, cfg.dec_days_end + 1):
        ds = f"2026-12-{day:02d}"
        urls.append(f"{VISION_BASE}/daily/{kind}/{symbol}/{interval}/{symbol}-{interval}-{ds}.zip")
    return urls


async def _download_symbol_vision(
    session: aiohttp.ClientSession,
    symbol: str,
    cfg: QuantConfig,
    sem: asyncio.Semaphore,
    min_expected_rows: int = 12000,
) -> pd.DataFrame:
    cache_file = cfg.data_dir / f"{symbol}_{cfg.interval}_v2.parquet"
    if cache_file.exists():
        cached = pd.read_parquet(cache_file)
        if len(cached) >= min_expected_rows:
            return cached

    k_urls = _build_vision_urls("klines", symbol, cfg.interval, cfg)
    p_urls = _build_vision_urls("premiumIndexKlines", symbol, cfg.interval, cfg)

    k_tasks = [_download_vision_zip_csv(session, u, sem) for u in k_urls]
    p_tasks = [_download_vision_zip_csv(session, u, sem) for u in p_urls]

    k_dfs, p_dfs = await asyncio.gather(
        asyncio.gather(*k_tasks),
        asyncio.gather(*p_tasks),
    )

    k_valid = [d for d in k_dfs if d is not None and not d.empty]
    if not k_valid:
        return pd.DataFrame()

    cols = [
        "open_time", "open", "high", "low", "close", "volume",
        "close_time", "quote_vol", "num_trades",
        "taker_buy_base", "taker_buy_quote", "ignore"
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
    df = df.drop_duplicates(subset=["open_time"]).sort_values("open_time").reset_index(drop=True)

    for c in ["open", "high", "low", "close", "volume", "quote_vol", "taker_buy_base", "taker_buy_quote"]:
        df[c] = pd.to_numeric(df[c], errors="coerce").astype("float64")
    df["num_trades"] = pd.to_numeric(df["num_trades"], errors="coerce").fillna(0).astype("int64")
    df["close_time"] = pd.to_numeric(df["close_time"], errors="coerce").fillna(0).astype("int64")

    p_valid = [d for d in p_dfs if d is not None and not d.empty]
    if p_valid:
        pcols = ["open_time", "prem_open", "prem_high", "prem_low", "prem_close"]
        norm_p = []
        for d in p_valid:
            d = d.iloc[:, :5].copy()
            d.columns = pcols
            norm_p.append(d)
        pdf = pd.concat(norm_p, ignore_index=True)
        pdf["open_time"] = pd.to_numeric(pdf["open_time"], errors="coerce")
        pdf = pdf.dropna(subset=["open_time"])
        pdf["open_time"] = pdf["open_time"].astype("int64")
        pdf = pdf.drop_duplicates(subset=["open_time"])
        for c in ["prem_open", "prem_high", "prem_low", "prem_close"]:
            pdf[c] = pd.to_numeric(pdf[c], errors="coerce").astype("float64")
        df = df.merge(pdf, on="open_time", how="left")
    else:
        for c in ["prem_open", "prem_high", "prem_low", "prem_close"]:
            df[c] = 0.0

    for c in ["prem_open", "prem_high", "prem_low", "prem_close"]:
        df[c] = df[c].ffill().fillna(0.0)

    df["symbol"] = symbol
    df["timestamp"] = pd.to_datetime(df["open_time"], unit="ms", utc=True)
    df.to_parquet(cache_file, index=False)
    return df


async def _fetch_all_vision_async(symbols: List[str], cfg: QuantConfig) -> Dict[str, pd.DataFrame]:
    sem = asyncio.Semaphore(32)  # S3 CDN handles parallel static zip reads effortlessly
    connector = aiohttp.TCPConnector(limit=64)
    async with aiohttp.ClientSession(connector=connector) as session:
        tasks = [_download_symbol_vision(session, sym, cfg, sem) for sym in symbols]
        dfs = await asyncio.gather(*tasks)
    return {sym: df for sym, df in zip(symbols, dfs) if not df.empty}


def fetch_historical_panel(symbols: List[str], cfg: QuantConfig) -> Dict[str, pd.DataFrame]:
    return asyncio.run(_fetch_all_vision_async(symbols, cfg))
