#!/usr/bin/env python3
"""Download and validate Binance Web3 public on-chain proxy candles.

The event-contract research uses Binance spot/futures symbols, while the
Binance Web3 market feed identifies assets by chain and contract address.
This module deliberately refuses symbol-only matching.  It verifies an exact
contract-address search result before downloading candles.

The public Binance Web3 Skill kline service currently exposes EVM/Solana
token feeds, not a native Bitcoin-mainnet asset feed.  A contract-address
request therefore uses explicitly labelled Ethereum wrapped proxies:
BTCUSDT -> WBTC and ETHUSDT -> WETH.  These are proxy diagnostics, not native
BTC/ETH data.  Native asset identities are recorded separately in
``data_onchain_v143/native_asset_identity_v143.json``.  In particular, the
``0xEeee...`` value returned for native ETH is a catalog sentinel and is never
sent as an ERC-20 contract address by this downloader.

Kline rows are one-minute DEX candles.  The downstream feature builder can
aggregate them to 10 minutes, but must retain the original timestamps and
never forward-fill volume/trade count as if activity existed.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
DATA_DIR = MODULE_DIR / "data_onchain" / "1m"
MANIFEST_PATH = MODULE_DIR / "data_onchain" / "manifest.json"

SEARCH_URL = (
    "https://web3.binance.com/bapi/defi/v5/public/wallet-direct/"
    "buw/wallet/market/token/search/ai"
)
KLINE_URL = "https://dquery.sintral.io/u-kline/v1/k-line/candles"
USER_AGENT = "binance-web3/2.0 (LimeFinance research)"
PAGE_LIMIT = 500
ONE_MINUTE_MS = 60_000


# Do not replace these with ticker-only lookups.  The address and the
# expected metadata are part of the research input and are checked at run
# time against Binance's exact-address search response.
# Identity reference only; intentionally not present in ASSET_MANIFEST.
ETH_NATIVE_CATALOG_SENTINEL = "0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE"
WETH_ETHEREUM_ADDRESS = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
WBTC_ETHEREUM_ADDRESS = "0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599"

ASSET_MANIFEST: dict[str, dict[str, Any]] = {
    "ETHUSDT": {
        "chain_id": "1",
        "platform": "ethereum",
        "contract_address": WETH_ETHEREUM_ADDRESS,
        "address_semantics": "erc20_wrapped_proxy_contract",
        "expected_name": "Wrapped Ether",
        "expected_symbol": "WETH",
        "expected_native_address_flag": False,
        "proxy_asset": "ETH",
        "proxy_type": "wrapped_proxy",
        "proxy_note": "Ethereum WETH is used because a contract-address request requires a real token contract; it is not native ETH.",
    },
    "BTCUSDT": {
        "chain_id": "1",
        "platform": "ethereum",
        "contract_address": WBTC_ETHEREUM_ADDRESS,
        "address_semantics": "erc20_wrapped_proxy_contract",
        "expected_name": "Wrapped BTC",
        "expected_symbol": "WBTC",
        "expected_native_address_flag": False,
        "proxy_asset": "BTC",
        "proxy_type": "wrapped_proxy",
        "proxy_note": "Ethereum WBTC is used because the public Web3 Skill kline feed does not expose Bitcoin mainnet.",
    },
}


def _utc_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat()


def _request_json(url: str, *, retries: int = 4) -> dict[str, Any]:
    headers = {
        "Accept-Encoding": "identity",
        "User-Agent": USER_AGENT,
    }
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            request = Request(url, headers=headers, method="GET")
            with urlopen(request, timeout=30) as response:
                payload = response.read().decode("utf-8")
            value = json.loads(payload)
            if not isinstance(value, dict):
                raise RuntimeError(f"non-object response from {url}")
            return value
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, RuntimeError) as exc:
            last_error = exc
            if attempt + 1 < retries:
                time.sleep(min(8.0, 1.5**attempt))
    raise RuntimeError(f"request failed after {retries} attempts: {url}: {last_error}")


def _asset(asset: str) -> dict[str, Any]:
    try:
        return ASSET_MANIFEST[asset]
    except KeyError as exc:
        raise ValueError(f"unsupported asset: {asset}; use {sorted(ASSET_MANIFEST)}") from exc


def verify_asset(asset: str) -> dict[str, Any]:
    """Verify exact chain/address/name/symbol before any historical download."""

    spec = _asset(asset)
    params = urlencode(
        {
            "keyword": spec["contract_address"],
            "chainIds": spec["chain_id"],
        }
    )
    response = _request_json(f"{SEARCH_URL}?{params}")
    if str(response.get("code")) not in {"0", "000000"}:
        raise RuntimeError(f"asset search failed for {asset}: {response}")
    matches = response.get("data") or []
    wanted = str(spec["contract_address"]).lower()
    exact = [
        item
        for item in matches
        if str(item.get("chainId")) == str(spec["chain_id"])
        and str(item.get("contractAddress", "")).lower() == wanted
    ]
    if len(exact) != 1:
        raise RuntimeError(
            f"exact address verification failed for {asset}: expected 1 match, got {len(exact)}"
        )
    item = exact[0]
    if str(item.get("name")) != str(spec["expected_name"]):
        raise RuntimeError(f"unexpected token name for {asset}: {item.get('name')!r}")
    if str(item.get("symbol")) != str(spec["expected_symbol"]):
        raise RuntimeError(f"unexpected token symbol for {asset}: {item.get('symbol')!r}")
    token_addresses = item.get("tokenAddresses") or []
    flags = [
        bool(token.get("nativeAddressFlag"))
        for token in token_addresses
        if str(token.get("chainId")) == str(spec["chain_id"])
        and str(token.get("contractAddress", "")).lower() == wanted
    ]
    if flags != [bool(spec["expected_native_address_flag"])]:
        raise RuntimeError(f"unexpected nativeAddressFlag for {asset}: {flags!r}")
    return {
        "asset": asset,
        "chain_id": spec["chain_id"],
        "platform": spec["platform"],
        "contract_address": spec["contract_address"],
        "address_semantics": spec["address_semantics"],
        "name": item.get("name"),
        "symbol": item.get("symbol"),
        "native_address_flag": flags[0],
        "proxy_asset": spec["proxy_asset"],
        "proxy_type": spec["proxy_type"],
        "proxy_note": spec.get("proxy_note"),
        "risk_level": item.get("riskLevel"),
        "token_id": item.get("tokenId"),
        "verified_at": datetime.now(timezone.utc).isoformat(),
    }


def fetch_page(spec: dict[str, Any], to_ms: int) -> list[list[Any]]:
    params = urlencode(
        {
            "platform": spec["platform"],
            "address": spec["contract_address"],
            "interval": "1min",
            "limit": PAGE_LIMIT,
            "to": int(to_ms),
        }
    )
    response = _request_json(f"{KLINE_URL}?{params}")
    status = response.get("status") or {}
    if str(status.get("error_code")) not in {"0", "0.0"}:
        raise RuntimeError(f"kline failed for {spec['asset']}: {status}")
    data = response.get("data") or []
    if not isinstance(data, list):
        raise RuntimeError(f"unexpected kline data for {spec['asset']}")
    return data


def download_asset(
    asset: str,
    *,
    start_ms: int,
    end_ms: int,
    sleep_seconds: float = 0.22,
    max_pages: int = 800,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    spec = _asset(asset)
    verified = verify_asset(asset)
    rows: list[list[Any]] = []
    cursor = int(end_ms)
    pages = 0
    while cursor >= start_ms:
        page = fetch_page({**spec, "asset": asset}, cursor)
        pages += 1
        if not page:
            break
        clean = [row for row in page if isinstance(row, list) and len(row) >= 7]
        timestamps = [int(row[5]) for row in clean]
        if not timestamps:
            break
        rows.extend(row[:7] for row in clean if start_ms <= int(row[5]) <= end_ms)
        oldest = min(timestamps)
        if pages == 1 or pages % 20 == 0:
            print(
                json.dumps(
                    {
                        "asset": asset,
                        "pages": pages,
                        "rows_collected": len(rows),
                        "oldest": _utc_iso(oldest),
                        "cursor": _utc_iso(cursor),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
        if oldest <= start_ms or oldest >= cursor:
            break
        cursor = oldest - ONE_MINUTE_MS
        if sleep_seconds > 0:
            time.sleep(sleep_seconds)
        if pages >= max_pages:
            raise RuntimeError(f"max_pages reached for {asset}; oldest={_utc_iso(oldest)}")

    frame = pd.DataFrame(
        rows,
        columns=["open", "high", "low", "close", "volume", "timestamp_ms", "trade_count"],
    )
    if frame.empty:
        raise RuntimeError(f"no kline rows downloaded for {asset}")
    numeric_price_columns = ["open", "high", "low", "close", "volume"]
    for column in numeric_price_columns:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    # The public WBTC response currently returns a null seventh field for
    # every row.  Null means "trade count unavailable", not a bad candle.
    # Keep the row, expose the availability flag, and use zero only as a
    # neutral value for downstream rolling volume features.
    frame["trade_count_available"] = frame["trade_count"].notna()
    frame["trade_count"] = pd.to_numeric(frame["trade_count"], errors="coerce").fillna(0.0)
    frame["timestamp_ms"] = pd.to_numeric(frame["timestamp_ms"], errors="coerce").astype("int64")
    before_dedup = len(frame)
    frame = frame.dropna(subset=[*numeric_price_columns, "timestamp_ms"])
    frame = frame.drop_duplicates("timestamp_ms").sort_values("timestamp_ms")
    frame["event_time"] = pd.to_datetime(frame["timestamp_ms"], unit="ms", utc=True)
    frame["asset"] = asset
    frame["chain_id"] = spec["chain_id"]
    frame["contract_address"] = spec["contract_address"]
    frame = frame.reset_index(drop=True)
    metadata = {
        **verified,
        "requested_start": _utc_iso(start_ms),
        "requested_end": _utc_iso(end_ms),
        "downloaded_start": frame["event_time"].min().isoformat(),
        "downloaded_end": frame["event_time"].max().isoformat(),
        "row_count": int(len(frame)),
        "pages": pages,
        "one_minute_timestamp_duplicates_removed": int(before_dedup - len(frame)),
        "trade_count_missing_rows": int((~frame["trade_count_available"]).sum()),
    }
    return frame, metadata


def _parse_ms(value: str) -> int:
    try:
        return int(value)
    except ValueError:
        parsed = pd.Timestamp(value)
        if parsed.tzinfo is None:
            parsed = parsed.tz_localize("UTC")
        return int(parsed.timestamp() * 1000)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", default="2026-02-12T18:38:00Z", help="UTC ISO time or epoch milliseconds")
    parser.add_argument("--end", default="2026-08-17T19:53:00Z", help="UTC ISO time or epoch milliseconds")
    parser.add_argument("--asset", action="append", choices=sorted(ASSET_MANIFEST), dest="assets")
    parser.add_argument("--sleep", type=float, default=0.22, help="seconds between pages")
    parser.add_argument("--max-pages", type=int, default=800)
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()

    start_ms = _parse_ms(args.start)
    end_ms = _parse_ms(args.end)
    if start_ms >= end_ms:
        raise SystemExit("--start must be before --end")
    assets = args.assets or sorted(ASSET_MANIFEST)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "source": "Binance Web3 public Skill kline service",
        "endpoint": KLINE_URL,
        "interval": "1min",
        "requested_start": _utc_iso(start_ms),
        "requested_end": _utc_iso(end_ms),
        "assets": {},
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    for asset in assets:
        if args.verify_only:
            manifest["assets"][asset] = verify_asset(asset)
            print(json.dumps(manifest["assets"][asset], ensure_ascii=False), flush=True)
            continue
        frame, metadata = download_asset(
            asset,
            start_ms=start_ms,
            end_ms=end_ms,
            sleep_seconds=max(0.0, args.sleep),
            max_pages=max(1, args.max_pages),
        )
        filename = f"{asset}_{_asset(asset)['proxy_type']}_ethereum_1m.csv"
        path = DATA_DIR / filename
        frame.to_csv(path, index=False, encoding="utf-8-sig")
        manifest["assets"][asset] = {**metadata, "file": str(path.relative_to(MODULE_DIR.parent))}
        print(json.dumps({"saved": str(path), **metadata}, ensure_ascii=False), flush=True)
    MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST_PATH.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"manifest": str(MANIFEST_PATH), "assets": assets}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
