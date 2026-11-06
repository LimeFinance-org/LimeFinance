"""Official Binance trading rules: exchangeInfo filters + leverage brackets (MMR tiers).

Only the *current* rules are published, so research uses one dated snapshot
(PLAN.md 1.2). Live trading re-reads /fapi/v1/exchangeInfo and the signed
/fapi/v1/leverageBracket instead.
"""
from __future__ import annotations

import gzip
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import requests

from perp.config import SNAPSHOT_DIR

# fapi.binance.com answers HTTP 451 from some regions; www.binance.com serves the same document.
EXCHANGE_INFO_URLS = ["https://fapi.binance.com/fapi/v1/exchangeInfo",
                      "https://www.binance.com/fapi/v1/exchangeInfo"]
BRACKETS_URL = "https://www.binance.com/bapi/futures/v1/friendly/future/common/brackets"


@dataclass(frozen=True)
class Tier:
    floor: float          # notional floor (USDT)
    cap: float            # notional cap (USDT)
    mmr: float            # maintenance margin rate
    cum: float            # maintenance amount (速算数)
    max_leverage: int


@dataclass(frozen=True)
class SymbolRules:
    symbol: str
    tick_size: float
    step_size: float          # LOT_SIZE
    market_step_size: float   # MARKET_LOT_SIZE
    min_qty: float
    market_max_qty: float
    min_notional: float
    liquidation_fee: float
    market_take_bound: float
    onboard_ms: int
    tiers: tuple[Tier, ...]

    def tier_for(self, notional: float) -> Tier:
        n = abs(notional)
        for t in self.tiers:
            if n <= t.cap:
                return t
        return self.tiers[-1]

    def maint_margin(self, notional: float) -> float:
        t = self.tier_for(notional)
        return abs(notional) * t.mmr - t.cum

    def max_leverage_at(self, notional: float) -> int:
        return self.tier_for(notional).max_leverage

    def order_min_notional(self, floor: float) -> float:
        return max(self.min_notional, floor)


def _fetch_exchange_info() -> bytes:
    last: Exception | None = None
    for url in EXCHANGE_INFO_URLS:
        try:
            r = requests.get(url, timeout=30)
            if r.status_code == 200:
                return r.content
            last = RuntimeError(f"{url} -> HTTP {r.status_code}")
        except requests.RequestException as e:
            last = e
    raise RuntimeError(f"exchangeInfo unavailable: {last}")


def take_snapshot(out_dir: Path | None = None) -> Path:
    """Fetch rules now and write snapshots/<date>/ with raw gz copies and a manifest."""
    ei = _fetch_exchange_info()
    br = requests.post(BRACKETS_URL, json={}, timeout=30)
    br.raise_for_status()
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    out = out_dir or SNAPSHOT_DIR / day
    out.mkdir(parents=True, exist_ok=True)
    manifest = {"taken_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"), "files": {}}
    for name, body in (("exchangeInfo.json.gz", ei), ("brackets.json.gz", br.content)):
        (out / name).write_bytes(gzip.compress(body, mtime=0))
        manifest["files"][name] = {"sha256_raw": hashlib.sha256(body).hexdigest(), "bytes_raw": len(body)}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2))
    return out


def _f(filters: list[dict], ftype: str, key: str, default: float = 0.0) -> float:
    for f in filters:
        if f["filterType"] == ftype:
            return float(f[key])
    return default


def load_rules(snapshot: Path | None = None) -> dict[str, SymbolRules]:
    """USDT-margined perpetual rules from a snapshot directory (latest by default)."""
    if snapshot is None:
        snapshot = sorted(p for p in SNAPSHOT_DIR.iterdir() if p.is_dir())[-1]
    ei = json.loads(gzip.decompress((snapshot / "exchangeInfo.json.gz").read_bytes()))
    br = json.loads(gzip.decompress((snapshot / "brackets.json.gz").read_bytes()))["data"]["brackets"]
    tiers = {
        b["symbol"]: tuple(
            Tier(float(t["bracketNotionalFloor"]), float(t["bracketNotionalCap"]),
                 float(t["bracketMaintenanceMarginRate"]), float(t["cumFastMaintenanceAmount"]),
                 int(t["maxOpenPosLeverage"]))
            for t in sorted(b["riskBrackets"], key=lambda t: t["bracketSeq"]))
        for b in br
    }
    rules: dict[str, SymbolRules] = {}
    for s in ei["symbols"]:
        if s.get("contractType") != "PERPETUAL" or s.get("quoteAsset") != "USDT":
            continue
        if s["symbol"] not in tiers:
            continue
        fl = s["filters"]
        rules[s["symbol"]] = SymbolRules(
            symbol=s["symbol"],
            tick_size=_f(fl, "PRICE_FILTER", "tickSize"),
            step_size=_f(fl, "LOT_SIZE", "stepSize"),
            market_step_size=_f(fl, "MARKET_LOT_SIZE", "stepSize"),
            min_qty=_f(fl, "LOT_SIZE", "minQty"),
            market_max_qty=_f(fl, "MARKET_LOT_SIZE", "maxQty"),
            min_notional=_f(fl, "MIN_NOTIONAL", "notional", 5.0),
            liquidation_fee=float(s.get("liquidationFee", 0.0125)),
            market_take_bound=float(s.get("marketTakeBound", 0.05)),
            onboard_ms=int(s.get("onboardDate", 0)),
            tiers=tiers[s["symbol"]],
        )
    return rules


# Gold-backed tokens are listed as COIN but track a commodity, not the crypto market.
COMMODITY_PEGGED = {"PAXGUSDT", "XAUTUSDT"}


def non_crypto_symbols(snapshot: Path | None = None) -> set[str]:
    """Symbols that are not crypto perpetuals and must never enter the universe:
    stock / commodity contracts (contractType TRADIFI_PERPETUAL), index contracts
    (BTCDOM etc.), pre-market contracts, and gold-pegged tokens. Includes symbols
    that are already settling, so delisted ones present in Vision are excluded too."""
    if snapshot is None:
        snapshot = sorted(p for p in SNAPSHOT_DIR.iterdir() if p.is_dir())[-1]
    ei = json.loads(gzip.decompress((snapshot / "exchangeInfo.json.gz").read_bytes()))
    out = set(COMMODITY_PEGGED)
    for s in ei["symbols"]:
        if s.get("contractType") == "TRADIFI_PERPETUAL" or s.get("underlyingType") in ("EQUITY", "COMMODITY", "INDEX", "PREMARKET"):
            out.add(s["symbol"])
    return out
