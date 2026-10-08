#!/usr/bin/env python3
"""Run the frozen V114 model test on address-corrected V142 features."""

from __future__ import annotations

import sys
from pathlib import Path


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import onchain_features_v142 as address_features  # noqa: E402
import sequential_10m_onchain_model_v114 as base_model  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v142"
FEATURES_PATH = MODULE_DIR / "data_onchain_v142" / "10m" / "onchain_features_10m_v113.csv"


def main() -> int:
    # Keep the V93/V114 policy, model family, rolling window, and holdout
    # guard fixed.  Only the independently generated address-corrected
    # feature table and output directory change.
    base_model.RESULTS_DIR = RESULTS_DIR
    base_model.FEATURES_PATH = FEATURES_PATH
    base_model.onchain.FEATURE_MANIFEST = address_features.FEATURE_MANIFEST
    status = base_model.main()
    report_path = RESULTS_DIR / "REPORT_V114.md"
    if report_path.exists():
        text = report_path.read_text(encoding="utf-8")
        text = text.replace("V114", "V142").replace("v114", "v142").replace("v113", "v142")
        text = text.replace("ETH原生币/WBTC代理", "WETH/WBTC真实合约代理")
        report_path.rename(RESULTS_DIR / "REPORT_V142.md")
        (RESULTS_DIR / "REPORT_V142.md").write_text(text, encoding="utf-8")
    metadata_path = RESULTS_DIR / "run_metadata_v114.json"
    if metadata_path.exists():
        metadata_path.rename(RESULTS_DIR / "run_metadata_v142.json")
    frontier_path = RESULTS_DIR / "onchain_model_frontier_v114.csv"
    if frontier_path.exists():
        frontier_path.rename(RESULTS_DIR / "onchain_model_frontier_v142.csv")
    for name in ("signal_audit_old_oos_v114.csv", "signal_audit_recent_v114.csv"):
        path = RESULTS_DIR / name
        if path.exists():
            path.rename(RESULTS_DIR / name.replace("v114", "v142"))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
