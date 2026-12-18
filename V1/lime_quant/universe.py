import datetime
import json
from typing import Dict, List, Tuple
import requests

from .config import QuantConfig

# Exclude leveraged/inverse ETFs, synthetic wrappers, and ultra-volatile small-cap/IPO story stocks
EXCLUDED_TICKERS = {
    "SOXL", "SOXS", "TQQQ", "SQQQ", "NVDL", "NVD", "TSLL", "AMDL",
    "MSTU", "MUU", "MVLL", "INTW", "TMF", "TBT", "KORU", "TZA",
    "UVXY", "SHAZ", "SKDD", "SKUU", "SNXX", "STXX", "DAMD", "ANUU",
    "ANDD", "AGPU", "DRAM", "RAM", "CBRS", "SPCX", "ANT", "BOT",
    "BBX", "BNC", "BSP", "CYPH", "FWDI", "LYTE", "SECZ", "SKHY",
    "STRC", "USDEX", "ZCSH", "BITO", "IBIT",
    # Small/mid-cap recent IPO / speculative story rockets ("排雷：只留大市值高流动性蓝筹")
    "NBIS", "RKLB", "BE", "CRWV", "CRCL", "SNDK", "OKLO",
}

BENCHMARK_ETFS = {"SPYUSDT", "QQQUSDT"}
CRYPTO_CORES = {"BTCUSDT", "ETHUSDT", "HYPEUSDT"}

SECTOR_MAP: Dict[str, str] = {
    # Core Crypto Assets requested by user
    "BTCUSDT": "Crypto_Major",
    "ETHUSDT": "Crypto_Major",
    "HYPEUSDT": "Crypto_Major",
    # US Market Benchmarks (used for cross-sectional features, not traded directly unless enabled)
    "SPYUSDT": "Benchmark",
    "QQQUSDT": "Benchmark",
    # Big Tech / Internet Platforms
    "AAPLUSDT": "BigTech",
    "MSFTUSDT": "BigTech",
    "GOOGLUSDT": "BigTech",
    "AMZNUSDT": "BigTech",
    "METAUSDT": "BigTech",
    "TSLAUSDT": "BigTech",
    "NFLXUSDT": "BigTech",
    "BABAUSDT": "BigTech",
    "PDDUSDT": "BigTech",
    "UBERUSDT": "BigTech",
    # Semiconductors, Memory & AI Hardware
    "NVDAUSDT": "Semis_AI",
    "AMDUSDT": "Semis_AI",
    "MUUSDT": "Semis_AI",
    "SNDKUSDT": "Semis_AI",
    "AVGOUSDT": "Semis_AI",
    "TSMUSDT": "Semis_AI",
    "INTCUSDT": "Semis_AI",
    "MRVLUSDT": "Semis_AI",
    "LITEUSDT": "Semis_AI",
    "WDCUSDT": "Semis_AI",
    "QCOMUSDT": "Semis_AI",
    "ARMUSDT": "Semis_AI",
    "COHRUSDT": "Semis_AI",
    "AAOIUSDT": "Semis_AI",
    "DELLUSDT": "Semis_AI",
    # Cloud, AI Infra & Enterprise Software
    "ORCLUSDT": "Cloud_Software",
    "PLTRUSDT": "Cloud_Software",
    "NBISUSDT": "Cloud_Software",
    "CRWVUSDT": "Cloud_Software",
    "PANWUSDT": "Cloud_Software",
    "CRWDUSDT": "Cloud_Software",
    "SNOWUSDT": "Cloud_Software",
    "NETUSDT": "Cloud_Software",
    "CRMUSDT": "Cloud_Software",
    "ADBEUSDT": "Cloud_Software",
    "DDOGUSDT": "Cloud_Software",
    # Crypto-Linked & Fintech / Financials
    "MSTRUSDT": "Fintech_Crypto",
    "CRCLUSDT": "Fintech_Crypto",
    "COINUSDT": "Fintech_Crypto",
    "HOODUSDT": "Fintech_Crypto",
    "SOFIUSDT": "Fintech_Crypto",
    "MARAUSDT": "Fintech_Crypto",
    "JPMUSDT": "Fintech_Crypto",
    "GSUSDT": "Fintech_Crypto",
    # Energy, Aerospace, Healthcare & Consumer
    "BEUSDT": "Energy_Space_Bio",
    "RKLBUSDT": "Energy_Space_Bio",
    "MRNAUSDT": "Energy_Space_Bio",
    "LLYUSDT": "Energy_Space_Bio",
    "CEGUSDT": "Energy_Space_Bio",
    "VSTUSDT": "Energy_Space_Bio",
    "OKLOUSDT": "Energy_Space_Bio",
    "XOMUSDT": "Energy_Space_Bio",
    "WMTUSDT": "Energy_Space_Bio",
}


def get_asset_class(symbol: str) -> str:
    if symbol in CRYPTO_CORES:
        return "Crypto"
    if symbol in BENCHMARK_ETFS:
        return "Benchmark"
    return "US_Equity"


def build_multi_asset_universe(cfg: QuantConfig, force_refresh: bool = False) -> Tuple[List[dict], List[str]]:
    """
    Builds the multi-asset universe combining:
      1) User-requested core Crypto perpetuals: BTCUSDT, ETHUSDT, HYPEUSDT
      2) US Equity Benchmarks: QQQUSDT, SPYUSDT
      3) 3-Layer Screened Top High-Liquidity US Stock Perpetuals
    """
    out_path = cfg.data_dir / "universe.json"

    existing_equities: List[dict] = []
    if out_path.exists() and not force_refresh:
        cached = json.loads(out_path.read_text(encoding="utf-8"))
        existing_equities = [
            x for x in cached
            if x["symbol"] not in CRYPTO_CORES and x["baseAsset"] not in EXCLUDED_TICKERS
        ]

    if not existing_equities:
        resp_info = requests.get("https://fapi.binance.com/fapi/v1/exchangeInfo", timeout=15).json()
        if "symbols" not in resp_info:
            raise RuntimeError(f"Binance exchangeInfo unavailable: {resp_info}")
        tickers_24h = {
            x["symbol"]: float(x["quoteVolume"])
            for x in requests.get("https://fapi.binance.com/fapi/v1/ticker/24hr", timeout=15).json()
        }
        book_tickers = {
            x["symbol"]: x
            for x in requests.get("https://fapi.binance.com/fapi/v1/ticker/bookTicker", timeout=15).json()
        }

        now_utc = datetime.datetime.now(datetime.UTC)
        candidates = []
        for s in resp_info["symbols"]:
            sym = s["symbol"]
            base = s["baseAsset"]
            if s["status"] != "TRADING" or s.get("underlyingType") != "EQUITY" or s["quoteAsset"] != "USDT":
                continue
            if base in EXCLUDED_TICKERS:
                continue
            if sym not in BENCHMARK_ETFS and sym not in SECTOR_MAP:
                continue
            vol_usd = tickers_24h.get(sym, 0.0)
            bt = book_tickers.get(sym)
            if not bt:
                continue
            bid, ask = float(bt["bidPrice"]), float(bt["askPrice"])
            if bid <= 0 or ask <= 0:
                continue
            spread_bps = (ask - bid) / ((ask + bid) * 0.5) * 1e4
            onboard_dt = datetime.datetime.fromtimestamp(s["onboardDate"] / 1000.0, datetime.UTC)
            age_days = (now_utc - onboard_dt).days

            if sym not in BENCHMARK_ETFS:
                if vol_usd < cfg.min_quote_vol_24h_usd or spread_bps > cfg.max_spread_bps or age_days < cfg.min_history_days:
                    continue

            candidates.append({
                "symbol": sym,
                "baseAsset": base,
                "assetClass": get_asset_class(sym),
                "sector": SECTOR_MAP.get(sym, "Other"),
                "quoteVol24hM": round(vol_usd / 1e6, 2),
                "spreadBps": round(spread_bps, 2),
                "onboardDate": onboard_dt.strftime("%Y-%m-%d"),
                "ageDays": age_days,
            })

        candidates.sort(key=lambda x: (x["symbol"] in BENCHMARK_ETFS, x["quoteVol24hM"]), reverse=True)
        sector_counts: Dict[str, int] = {}
        for item in candidates:
            sec = item["sector"]
            if sec == "Benchmark":
                existing_equities.append(item)
                continue
            if sector_counts.get(sec, 0) >= cfg.max_per_sector_universe:
                continue
            if len(existing_equities) >= cfg.target_us_equity_size:
                break
            existing_equities.append(item)
            sector_counts[sec] = sector_counts.get(sec, 0) + 1
    else:
        for item in existing_equities:
            item["assetClass"] = get_asset_class(item["symbol"])

    # Prepend user-requested Core Crypto symbols (BTCUSDT, ETHUSDT, HYPEUSDT)
    crypto_entries = []
    for sym in cfg.core_crypto_symbols:
        base = sym.replace("USDT", "")
        crypto_entries.append({
            "symbol": sym,
            "baseAsset": base,
            "assetClass": "Crypto",
            "sector": "Crypto_Major",
            "quoteVol24hM": 5000.0 if base in ("BTC", "ETH") else 800.0,
            "spreadBps": 0.10 if base in ("BTC", "ETH") else 0.45,
            "onboardDate": "2020-01-01" if base in ("BTC", "ETH") else "2025-05-30",
            "ageDays": 365,
        })

    full_universe = crypto_entries + existing_equities
    out_path.write_text(json.dumps(full_universe, indent=2, ensure_ascii=False), encoding="utf-8")
    symbols = [x["symbol"] for x in full_universe]
    return full_universe, symbols
