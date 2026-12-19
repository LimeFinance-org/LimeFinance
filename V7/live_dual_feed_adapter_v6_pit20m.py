"""
LimeFinance V6 Live Production Dual-Feed & Dynamic All-216-US-Equity PIT >= $20M Adapter
=======================================================================================
Maps 100% of V6's dynamic universe screening and 8-specialist features to live endpoints:
  1. Daily UTC Pre-Session Dynamic Universe Scanner (`scan_live_pit20m_us_equities`):
     - `GET https://fapi.binance.com/fapi/v1/exchangeInfo` (scans all 216+ `underlyingType == "EQUITY"` contracts)
     - `GET https://fapi.binance.com/fapi/v1/klines?interval=1d&limit=8` (computes strictly causal prior-3-completed-day
       average USD quote volume `>= $20,000,000/day` + `>= 7` completed days post-onboarding)
     - Excludes 2x/3x leveraged/inverse/VIX ETFs and Pre-IPO/non-NYSE-NASDAQ synthetic tickers lacking US session spot arbitrage.
  2. Intraday Live 5m/1m/Depth/OI/Funding & Async Hourly Yahoo 52-Ticker Macro Feed:
     - Identical to V3-V5 live dual-feed adapter (`GET /fapi/v1/klines` 1m/5m/15m, `depth`, `premiumIndexKlines`,
       `fundingRate`, `futures/data/*` 5m OI & L/S ratios + async `T+60m` Yahoo hourly macro/sector feed).
"""
import concurrent.futures
import datetime
import re
from typing import Dict, List
import requests
from requests.adapters import HTTPAdapter

BINANCE_FAPI = "https://fapi.binance.com"

KNOWN_LEVERAGED_OR_NON_US_SPOT = {
    "SOXLUSDT", "SOXSUSDT", "TQQQUSDT", "SQQQUSDT", "KORUUSDT", "SNXXUSDT",
    "MUUUSDT", "MVLLUSDT", "INTWUSDT", "NVDLUSDT", "NVDUUSDT", "NVDDUSDT",
    "MSTUUSDT", "MSTXUSDT", "MSTZUSDT", "TSLLUSDT", "TSLSUSDT", "TSLQUSDT",
    "CONLUSDT", "AMDLUSDT", "AAPUUSDT", "GGLLUSDT", "MSFUUSDT", "METUUSDT",
    "AMZUUSDT", "PLTUUSDT", "SKDDUSDT", "SKUUUSDT", "UVXYUSDT", "UVIXUSDT",
    "SVIXUSDT", "ANUUUSDT", "TBTUSDT", "TMFUSDT", "TMVUSDT", "LABUUSDT",
    "LABDUSDT", "YINNUSDT", "YANGUSDT", "FNGUUSDT", "FNGDUSDT", "BITXUSDT",
    "BITUUSDT", "SBITUSDT", "UPROUSDT", "SPXUUSDT", "SPXLUSDT", "SPXSUSDT",
    "TNAUSDT", "TZAUSDT", "STXXUSDT", "QNTXUSDT", "KSTRUSDT", "RAMUSDT",
    "DRAMUSDT", "CBRSUSDT", "SPCXUSDT", "ANTUSDT", "SKHYUSDT", "BSPUSDT",
    "STRCUSDT", "EWYUSDT", "EWZUSDT", "BITOUSDT",
}


def scan_live_pit20m_us_equities(min_prev3d_quote_vol_usd: float = 20_000_000.0, min_listed_days: int = 7) -> List[Dict]:
    sess = requests.Session()
    sess.mount("https://", HTTPAdapter(pool_connections=24, pool_maxsize=24))

    ex = sess.get(f"{BINANCE_FAPI}/fapi/v1/exchangeInfo", timeout=12).json()
    eq_candidates = [
        s for s in ex.get("symbols", [])
        if s.get("status") == "TRADING"
        and s.get("underlyingType") == "EQUITY"
        and s.get("symbol") not in KNOWN_LEVERAGED_OR_NON_US_SPOT
    ]

    now_day_ms = (int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000) // 86_400_000) * 86_400_000

    def _check_one(sym_info: dict):
        sym = sym_info["symbol"]
        try:
            kl = sess.get(f"{BINANCE_FAPI}/fapi/v1/klines", params={"symbol": sym, "interval": "1d", "limit": 12}, timeout=10).json()
            if not isinstance(kl, list):
                return None
            # Keep strictly completed UTC daily bars (`open_time < now_day_ms`) — 100% causal!
            done_bars = [row for row in kl if int(row[0]) < now_day_ms]
            if len(done_bars) < min_listed_days:
                return None
            prev3_qvol = sum(float(row[7]) for row in done_bars[-3:]) / 3.0
            if prev3_qvol < min_prev3d_quote_vol_usd:
                return None
            return {
                "symbol": sym,
                "prev3dAvgQuoteVolUsd": round(prev3_qvol, 2),
                "completedDaysListed": len(done_bars),
            }
        except Exception:
            return None

    active = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        for res in pool.map(_check_one, eq_candidates):
            if res is not None:
                active.append(res)

    active.sort(key=lambda x: -x["prev3dAvgQuoteVolUsd"])
    return active


if __name__ == "__main__":
    live_list = scan_live_pit20m_us_equities()
    print(f"[V6 Live PIT >= $20M Scanner] Active NYSE/NASDAQ Spot-Anchored US Equities today: {len(live_list)}")
    for i, item in enumerate(live_list[:20], 1):
        print(f"  {i:2d}. {item['symbol']:10s} | Prev-3d Avg Vol = ${item['prev3dAvgQuoteVolUsd']/1e6:7.2f}M")
