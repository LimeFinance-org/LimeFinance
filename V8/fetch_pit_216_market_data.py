import concurrent.futures
import io
import json
import re
import time
import urllib.parse
import zipfile
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pandas as pd
import requests
from requests.adapters import HTTPAdapter

from build_and_train_v3_pure_binance import _aggregate_1m_to_5m_micro
from lime_quant.data_fetcher_5m import VISION_BASE, _date_list, _parse_bookdepth_zip, _parse_klines_zip, _parse_metrics_zip

SCRATCH = Path(r"C:\Users\baby\.gemini\antigravity\brain\15a4c872-8d95-4a08-9637-c88fafc43d25\scratch")
DATA_DIR = Path(r"c:\Users\baby\Desktop\LimeFinance\data")
OUT_DIR = DATA_DIR / "pit_market_v6"
OUT_DIR.mkdir(parents=True, exist_ok=True)

METRIC_COLS = [
    "sum_open_interest",
    "sum_open_interest_value",
    "sum_toptrader_long_short_ratio",
    "count_long_short_ratio",
    "sum_taker_long_short_vol_ratio",
]


def _make_session(pool_size: int = 32) -> requests.Session:
    s = requests.Session()
    ad = HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size)
    s.mount("https://", ad)
    return s


def _get_bytes_retry(sess: requests.Session, url: str) -> Optional[bytes]:
    for attempt in range(3):
        try:
            r = sess.get(url, timeout=18)
            if r.status_code == 404:
                return None
            if r.status_code == 200:
                return r.content
        except Exception:
            pass
        time.sleep(0.25 * (attempt + 1))
    return None


def check_yahoo_leveraged_etf(sess: requests.Session, symbol: str) -> Dict:
    ticker = symbol.replace("USDT", "")
    enc = urllib.parse.quote(ticker, safe="")
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{enc}?interval=1d&range=5d"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    try:
        r = sess.get(url, headers=headers, timeout=10)
        if r.status_code != 200:
            return {"symbol": symbol, "yahooFound": False, "longName": "", "isLeveraged": False}
        res = r.json().get("chart", {}).get("result")
        if not res:
            return {"symbol": symbol, "yahooFound": False, "longName": "", "isLeveraged": False}
        meta = res[0].get("meta", {})
        lname = str(meta.get("longName") or meta.get("shortName") or "")
        itype = str(meta.get("instrumentType") or "")
        is_lev = bool(
            re.search(r"\b(2x|3x|1\.5x|-2x|-3x|ultra|leveraged|bull\s*2x|bear\s*2x|daily\s+target\s+2x|direxion.*bull|direxion.*bear|graniteshares\s+2x|t-rex\s+2x|tradr\s+2x)\b", lname, re.I)
        )
        return {"symbol": symbol, "yahooFound": True, "instrumentType": itype, "longName": lname, "isLeveraged": is_lev}
    except Exception:
        return {"symbol": symbol, "yahooFound": False, "longName": "", "isLeveraged": False}


def fetch_full_symbol_bundle(symbol: str, onboard_str: str) -> Optional[Dict]:
    sym_5m_path = OUT_DIR / f"{symbol}_5m_mardec.parquet"
    sym_1m_path = OUT_DIR / f"{symbol}_1m_micro5m.parquet"
    sym_fr_path = OUT_DIR / f"{symbol}_funding.parquet"

    sess = _make_session(24)
    start_dt = max("2026-03-01", onboard_str[:10]) if onboard_str else "2026-03-01"
    start_ym = start_dt[:7]

    all_months = ["2026-03", "2026-04", "2026-05", "2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]
    months = [m for m in all_months if m >= start_ym]
    dec_days = [f"2026-12-{d:02d}" for d in range(1, 18) if f"2026-12-{d:02d}" >= start_dt]
    # Also include daily klines for the partial first month if onboarded mid-month (e.g., Nov 17 -> monthly zip for 2026-11 may or may not exist, daily fallback ensures 100% coverage!)
    first_month_days = []
    if start_dt > f"{start_ym}-01" and start_ym <= "2026-11":
        end_m = pd.Timestamp(f"{start_ym}-01").days_in_month
        first_month_days = [f"{start_ym}-{d:02d}" for d in range(int(start_dt[8:10]), end_m + 1)]

    # 1) 5m Klines + Premium + Metrics + BookDepth
    if not sym_5m_path.exists():
        k_urls = (
            [f"{VISION_BASE}/monthly/klines/{symbol}/5m/{symbol}-5m-{ym}.zip" for ym in months]
            + [f"{VISION_BASE}/daily/klines/{symbol}/5m/{symbol}-5m-{ds}.zip" for ds in first_month_days + dec_days]
        )
        p_urls = (
            [f"{VISION_BASE}/monthly/premiumIndexKlines/{symbol}/5m/{symbol}-5m-{ym}.zip" for ym in months]
            + [f"{VISION_BASE}/daily/premiumIndexKlines/{symbol}/5m/{symbol}-5m-{ds}.zip" for ds in first_month_days + dec_days]
        )

        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
            k_raws = list(ex.map(lambda u: _get_bytes_retry(sess, u), k_urls))
            p_raws = list(ex.map(lambda u: _get_bytes_retry(sess, u), p_urls))

        k_dfs = [_parse_klines_zip(r) for r in k_raws if r is not None]
        k_valid = [d for d in k_dfs if d is not None and not d.empty]
        if not k_valid:
            return None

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
        df = df.drop_duplicates(subset=["open_time"]).sort_values("open_time").reset_index(drop=True)

        for c in ["open", "high", "low", "close", "volume", "quote_vol", "taker_buy_base", "taker_buy_quote"]:
            df[c] = pd.to_numeric(df[c], errors="coerce").astype("float64")
        df["num_trades"] = pd.to_numeric(df["num_trades"], errors="coerce").fillna(0).astype("int64")

        p_dfs = [_parse_klines_zip(r) for r in p_raws if r is not None]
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

        min_dt = pd.to_datetime(df["open_time"].min(), unit="ms", utc=True).strftime("%Y-%m-%d")
        m_dates = _date_list(max("2026-03-01", min_dt), "2026-12-17")
        m_urls = [f"{VISION_BASE}/daily/metrics/{symbol}/{symbol}-metrics-{ds}.zip" for ds in m_dates]
        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as ex:
            m_raws = list(ex.map(lambda u: _get_bytes_retry(sess, u), m_urls))
        m_valid = [d for d in (_parse_metrics_zip(r) for r in m_raws if r is not None) if d is not None and not d.empty]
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

        bd_dates = _date_list(max("2026-07-15", min_dt), "2026-12-17")
        bd_tasks = [(int(pd.Timestamp(ds, tz="UTC").timestamp() * 1000), f"{VISION_BASE}/daily/bookDepth/{symbol}/{symbol}-bookDepth-{ds}.zip") for ds in bd_dates]
        def _bd_work(it):
            dms, u = it
            raw = _get_bytes_retry(sess, u)
            return _parse_bookdepth_zip(raw, dms) if raw else None
        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as ex:
            bd_parts = [x for x in ex.map(_bd_work, bd_tasks) if x is not None and not x.empty]
        if bd_parts:
            bddf = pd.concat(bd_parts, ignore_index=True).drop_duplicates(subset=["open_time"]).sort_values("open_time")
            df = df.merge(bddf, on="open_time", how="left")
        else:
            for c in ["ob_imb_02", "ob_imb_10", "ob_imb_20", "ob_depth_10_usd"]:
                df[c] = np.nan

        df["symbol"] = symbol
        df["timestamp"] = pd.to_datetime(df["open_time"], unit="ms", utc=True)
        df.to_parquet(sym_5m_path, index=False)
    else:
        df = pd.read_parquet(sym_5m_path)

    # 2) 1m -> 5m causal micro-exhaustion
    if not sym_1m_path.exists():
        m1_urls = (
            [f"{VISION_BASE}/monthly/klines/{symbol}/1m/{symbol}-1m-{ym}.zip" for ym in months]
            + [f"{VISION_BASE}/daily/klines/{symbol}/1m/{symbol}-1m-{ds}.zip" for ds in first_month_days + dec_days]
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
            m1_raws = list(ex.map(lambda u: _get_bytes_retry(sess, u), m1_urls))
        m1_dfs = [_parse_klines_zip(r) for r in m1_raws if r is not None]
        m1_valid = [d for d in m1_dfs if d is not None and not d.empty]
        if m1_valid:
            c12 = ["open_time", "open", "high", "low", "close", "volume", "close_time", "quote_vol", "num_trades", "taker_buy_base", "taker_buy_quote", "ignore"]
            nm1 = []
            for d in m1_valid:
                d = d.iloc[:, :12].copy()
                d.columns = c12
                nm1.append(d)
            df1 = pd.concat(nm1, ignore_index=True)
            df1["open_time"] = pd.to_numeric(df1["open_time"], errors="coerce")
            df1 = df1.dropna(subset=["open_time"])
            df1["open_time"] = df1["open_time"].astype("int64")
            df1 = df1.drop_duplicates(subset=["open_time"]).sort_values("open_time").reset_index(drop=True)
            for col in ["open", "high", "low", "close", "volume", "quote_vol", "taker_buy_base", "taker_buy_quote"]:
                df1[col] = pd.to_numeric(df1[col], errors="coerce").fillna(0.0).astype("float64")
            agg1 = _aggregate_1m_to_5m_micro(df1, symbol)
            agg1.to_parquet(sym_1m_path, index=False)

    # 3) Settled Funding Rate from live REST API
    if not sym_fr_path.exists():
        cur_ms = int(pd.Timestamp("2026-03-01", tz="UTC").timestamp() * 1000)
        end_ms = int(pd.Timestamp("2026-12-18", tz="UTC").timestamp() * 1000)
        f_rows = []
        while cur_ms < end_ms:
            try:
                rr = sess.get("https://fapi.binance.com/fapi/v1/fundingRate", params={"symbol": symbol, "startTime": cur_ms, "limit": 1000}, timeout=12).json()
                if not isinstance(rr, list) or not rr:
                    break
                f_rows.extend(rr)
                last_t = int(rr[-1]["fundingTime"])
                if last_t <= cur_ms or len(rr) < 1000:
                    break
                cur_ms = last_t + 1
            except Exception:
                break
        if f_rows:
            fdf = pd.DataFrame(f_rows)
            fdf["fundingTime"] = pd.to_numeric(fdf["fundingTime"], errors="coerce").astype("int64")
            fdf["fundingRate"] = pd.to_numeric(fdf["fundingRate"], errors="coerce").astype("float32")
            fdf["symbol"] = symbol
            fdf[["symbol", "fundingTime", "fundingRate"]].drop_duplicates(subset=["fundingTime"]).sort_values("fundingTime").to_parquet(sym_fr_path, index=False)

    return {"symbol": symbol, "bars5m": len(df)}


def main():
    t0 = time.time()
    pit_meta = json.loads((SCRATCH / "pit_15m_summary.json").read_text(encoding="utf-8"))
    all_eq_info = {x["symbol"]: x for x in json.loads((SCRATCH / "all_216_equities.json").read_text(encoding="utf-8"))["equities"]}
    new_candidates = pit_meta["new_pit15m_symbols"]

    sess = _make_session(16)
    print(f"Checking Yahoo instrument metadata across {len(new_candidates)} new PIT-liquid symbols to filter hidden 2x/3x ETFs...", flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        ymeta = list(ex.map(lambda s: check_yahoo_leveraged_etf(sess, s), new_candidates))

    extra_lev = {m["symbol"] for m in ymeta if m["isLeveraged"]}
    # Also exclude known Binance custom 2x/synthetic leveraged tickers
    manual_lev = {"STXXUSDT", "QNTXUSDT", "KSTRUSDT", "RAMUSDT", "DRAMUSDT", "CBRSUSDT"}
    clean_new = []
    for m in ymeta:
        s = m["symbol"]
        if s in extra_lev or s in manual_lev:
            print(f"  [EXCLUDED Leveraged/Synthetic] {s:11s} -> {m.get('longName','')}", flush=True)
        else:
            clean_new.append(s)
            print(f"  [KEEP PIT-Liquid Equity]       {s:11s} -> {m.get('longName','(Binance Pre-IPO/Thematic)')}", flush=True)

    (OUT_DIR / "clean_new_pit_symbols.json").write_text(
        json.dumps({"clean_new_symbols": clean_new, "yahoo_meta": ymeta}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    print(f"\nDownloading full 5m + OI/LS + BookDepth + 1m + Funding history for {len(clean_new)} new PIT-liquid US equities (6 symbols in parallel)...", flush=True)
    done = []

    def _run_one(item):
        idx, sym = item
        onb = all_eq_info.get(sym, {}).get("onboardDate", "2026-03-01")
        st = time.time()
        res = fetch_full_symbol_bundle(sym, onb)
        if res:
            print(f"  [{idx:2d}/{len(clean_new)}] {sym:11s} (onboard={onb}): {res['bars5m']:,} 5m bars in {time.time()-st:.1f}s", flush=True)
        else:
            print(f"  [{idx:2d}/{len(clean_new)}] {sym:11s}: EMPTY/SKIPPED", flush=True)
        return res

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as sym_pool:
        for res in sym_pool.map(_run_one, list(enumerate(clean_new, 1))):
            if res:
                done.append(res)

    print(f"\nCompleted PIT market data pull: {len(done)}/{len(clean_new)} symbols cached in {time.time()-t0:.1f}s!", flush=True)


if __name__ == "__main__":
    main()
