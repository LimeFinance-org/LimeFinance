"""Frozen research constants. Changing anything here after the holdout is sealed
invalidates the holdout (see PLAN.md section 3)."""
from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # perp_system/
DATA_DIR = Path(os.environ.get("PERP_DATA_DIR", ROOT / "data"))
RAW_DIR = DATA_DIR / "raw"
PARQUET_DIR = DATA_DIR / "parquet"
SNAPSHOT_DIR = ROOT / "snapshots"


def _ms(s: str) -> int:
    return int(datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp() * 1000)


# --- time split (PLAN.md section 3) -------------------------------------
DATA_START = "2022-01-01"
DEV_START, DEV_END = "2022-01-01", "2025-12-31"          # inclusive days
FWD_START, FWD_END = "2026-01-01", "2026-08-14"
HOLDOUT_START, HOLDOUT_END = "2026-08-15", "2026-11-05"
MINUTE_DATA_START = "2024-01-01"                          # 1m bars start (PLAN v1)

# Everything with open_time >= this is sealed. Loaders refuse to return it
# unless the caller holds the holdout unlock token (set only by holdout_runner).
SEALED_FROM_MS = _ms(HOLDOUT_START)
HOLDOUT_UNLOCK_ENV = "PERP_HOLDOUT_UNLOCK"

# --- account rules (PLAN.md "已确认的决策 v1") ---------------------------
INITIAL_EQUITY = 1_000.0
MAX_TOTAL_NOTIONAL = 20_000.0      # absolute USDT cap, does not scale with equity
LEVERAGE = 20
MIN_ORDER_NOTIONAL = 5.0           # also >= symbol MIN_NOTIONAL filter
MAX_DRAWDOWN_HARD = 0.30          # v2 (2026-11-07): user prioritises returns, drawdown cap relaxed from 20%
MARGIN_MODE = "CROSS"
TAKER_FEE = 0.0005
MAKER_FEE = 0.0002

# --- universe (PLAN.md section 4) ---------------------------------------
MIN_LISTING_DAYS = 365             # point-in-time; user: skip short-listed symbols (1 year, disk budget)
MIN_AVG_QUOTE_VOLUME_7D = 20_000_000.0
MAX_UNIVERSE_SIZE = 150
EXCLUDED_BASES = {"USDC", "FDUSD", "TUSD", "USDP", "BUSD", "DAI", "USDE", "EUR", "GBP"}
