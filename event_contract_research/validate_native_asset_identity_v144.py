#!/usr/bin/env python3
"""Validate the no-mix-up BTC/ETH native and wrapped-proxy identity map.

This is a local semantic check.  It intentionally does not call a ticker-only
lookup and does not claim that a native Bitcoin EVM contract exists.
"""

from __future__ import annotations

import json
from pathlib import Path


MODULE_DIR = Path(__file__).resolve().parent
IDENTITY_PATH = MODULE_DIR / "data_onchain_v143" / "native_asset_identity_v143.json"
ETH_SENTINEL = "0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE"
WETH = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
WBTC = "0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599"


def main() -> int:
    payload = json.loads(IDENTITY_PATH.read_text(encoding="utf-8"))
    assets = payload["assets"]
    btc = assets["BTCUSDT"]
    eth = assets["ETHUSDT"]
    proxies = payload["explicit_wrapped_proxies"]

    assert btc["chain_id"] == "CT_0"
    assert btc["token_id"] == "NT_CT_0"
    assert btc["native_address_flag"] is True
    assert btc["catalog_address"] is None
    assert eth["chain_id"] == "1"
    assert eth["token_id"] == "NT_1"
    assert eth["native_address_flag"] is True
    assert eth["catalog_address"] == ETH_SENTINEL
    assert proxies["ETH"]["contract_address"] == WETH
    assert proxies["BTC"]["contract_address"] == WBTC
    assert all(item["native_address_flag"] is False for item in proxies.values())
    print("native/proxy identity validation: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
