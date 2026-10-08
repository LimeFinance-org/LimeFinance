#!/usr/bin/env python3
"""Download the V142 wrapped-proxy on-chain diagnostic dataset.

V142 is intentionally separate from the native-asset identity audit in
``data_onchain_v143/native_asset_identity_v143.json``.  It uses real Ethereum
ERC-20 contracts only as explicitly labelled proxy diagnostics:

* ETHUSDT -> WETH (proxy for native ETH, not ETH itself)
* BTCUSDT -> WBTC (proxy for native BTC, not BTC itself)

The downloader still uses the public Skill candle feed, because the signed
``/build`` endpoint requires credentials that are not present in this
workspace.  The manifest records the exact address, token name/symbol and
proxy semantics.  These files must not be described as native BTC/ETH data.
"""

from __future__ import annotations

import sys
from pathlib import Path


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import binance_web3_onchain as public_feed  # noqa: E402


V142_DATA_DIR = MODULE_DIR / "data_onchain_v142" / "1m"
V142_MANIFEST_PATH = MODULE_DIR / "data_onchain_v142" / "manifest_v142.json"

WETH_ETHEREUM_ADDRESS = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
WBTC_ETHEREUM_ADDRESS = "0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599"

ASSET_MANIFEST = {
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
        "proxy_note": "Ethereum WETH is used because the official Market API requires a real tokenContractAddress; it is not native ETH.",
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


def main() -> int:
    # Reuse the already-audited exact-address verifier and pagination logic,
    # but isolate both the manifest and the downloaded CSVs from the legacy
    # native-ETH dataset.
    public_feed.ASSET_MANIFEST = ASSET_MANIFEST
    public_feed.DATA_DIR = V142_DATA_DIR
    public_feed.MANIFEST_PATH = V142_MANIFEST_PATH
    return public_feed.main()


if __name__ == "__main__":
    raise SystemExit(main())
