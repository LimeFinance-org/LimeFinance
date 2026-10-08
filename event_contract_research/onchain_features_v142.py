#!/usr/bin/env python3
"""Build 10-minute features from the address-corrected V142 dataset."""

from __future__ import annotations

import sys
from pathlib import Path


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import binance_web3_onchain_v142 as address_corrected  # noqa: E402
import onchain_features_v113 as base_features  # noqa: E402


FEATURE_DIR = MODULE_DIR / "data_onchain_v142" / "10m"
FEATURE_MANIFEST = FEATURE_DIR / "manifest_v142.json"


def main() -> int:
    # ``onchain_features_v113`` contains the audited causal aggregation and
    # quality flags.  Point that implementation at the isolated V142
    # manifest/data without changing the legacy V113 artifacts.
    base_features.web3.ASSET_MANIFEST = address_corrected.ASSET_MANIFEST
    base_features.web3.MANIFEST_PATH = address_corrected.V142_MANIFEST_PATH
    base_features.FEATURE_DIR = FEATURE_DIR
    base_features.FEATURE_MANIFEST = FEATURE_MANIFEST
    return base_features.main()


if __name__ == "__main__":
    raise SystemExit(main())
