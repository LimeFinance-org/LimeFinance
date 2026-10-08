"""Dynamic USDⓈ-M symbol universe selection.

The configured-symbol path remains the default.  Dynamic mode uses the
official exchange-info contract metadata plus the all-symbol 24h ticker
snapshot, then scans the eligible symbols in rotating batches so a large
universe does not turn one 60-second cycle into an unbounded request storm.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import Any, Mapping

from .client import BinancePublicClient
from .config import AppConfig
from .storage import StateStore


# Binance USDⓈ-M symbols are ASCII identifiers.  Reject malformed/unicode
# values before they can be persisted or sent to a market-data endpoint.
_SYMBOL_RE = re.compile(r"^[A-Z0-9]+$")


def _valid_symbol(value: object) -> bool:
    return isinstance(value, str) and bool(_SYMBOL_RE.fullmatch(value))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _volume(row: Mapping[str, Any]) -> float | None:
    try:
        value = float(row.get("quoteVolume"))
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


@dataclass(frozen=True)
class UniverseResolution:
    managed_symbols: tuple[str, ...]
    eligible_symbols: tuple[str, ...]
    scan_symbols: tuple[str, ...]
    quote_volumes: dict[str, float]
    refreshed: bool
    refreshed_at: str | None
    cursor: int
    exchange_info: dict[str, Any] | None
    errors: tuple[str, ...]

    def state(self, *, mode: str) -> dict[str, Any]:
        return {
            "mode": mode,
            "managedSymbols": list(self.managed_symbols),
            "eligibleSymbols": list(self.eligible_symbols),
            "quoteVolumes": dict(self.quote_volumes),
            "refreshedAt": self.refreshed_at,
            "cursor": self.cursor,
        }

    def summary(self, *, mode: str, threshold: float, batch_size: int) -> dict[str, Any]:
        ranked = sorted(self.quote_volumes.items(), key=lambda item: item[1], reverse=True)
        return {
            "mode": mode,
            "quoteVolumeMin": threshold,
            "managedCount": len(self.managed_symbols),
            "eligibleCount": len(self.eligible_symbols),
            "scanBatchSize": batch_size,
            "scanCount": len(self.scan_symbols),
            "scanSymbols": list(self.scan_symbols),
            "topEligible": [
                {"symbol": symbol, "quoteVolume": volume}
                for symbol, volume in ranked[:10]
            ],
            "refreshed": self.refreshed,
            "refreshedAt": self.refreshed_at,
            "cursor": self.cursor,
            "errors": list(self.errors),
        }


class SymbolUniverse:
    """Resolve configured or volume-filtered U-margined perpetual symbols."""

    def __init__(self, config: AppConfig, state_store: StateStore) -> None:
        self.config = config
        self.state_store = state_store
        self._last_refresh_monotonic = 0.0
        self._refreshed_at: str | None = None
        self._managed_symbols: tuple[str, ...] = tuple(config.symbols)
        self._eligible_symbols: tuple[str, ...] = tuple(config.symbols)
        self._quote_volumes: dict[str, float] = {}
        self._cursor = 0
        saved = state_store.read().get("symbolUniverse")
        if isinstance(saved, dict) and saved.get("mode") == config.symbol_universe_mode:
            managed = saved.get("managedSymbols")
            eligible = saved.get("eligibleSymbols")
            volumes = saved.get("quoteVolumes")
            if isinstance(managed, list) and all(isinstance(item, str) for item in managed):
                self._managed_symbols = tuple(item for item in managed if _valid_symbol(item))
            if isinstance(eligible, list) and all(isinstance(item, str) for item in eligible):
                self._eligible_symbols = tuple(item for item in eligible if _valid_symbol(item))
            if isinstance(volumes, dict):
                self._quote_volumes = {
                    str(symbol): float(value)
                    for symbol, value in volumes.items()
                    if _valid_symbol(symbol) and isinstance(value, (int, float))
                }
            refreshed_at = saved.get("refreshedAt")
            self._refreshed_at = refreshed_at if isinstance(refreshed_at, str) else None
            try:
                self._cursor = max(0, int(saved.get("cursor", 0)))
            except (TypeError, ValueError):
                self._cursor = 0

    @property
    def dynamic(self) -> bool:
        return self.config.symbol_universe_mode == "ALL_USDT_PERPETUAL"

    def _is_due(self, force: bool) -> bool:
        return force or not self._eligible_symbols or (
            time.monotonic() - self._last_refresh_monotonic >= self.config.universe_refresh_seconds
        )

    @staticmethod
    def _contract_symbols(exchange_info: Mapping[str, Any]) -> tuple[str, ...]:
        result: list[str] = []
        for row in exchange_info.get("symbols", []):
            if not isinstance(row, Mapping):
                continue
            symbol = str(row.get("symbol", ""))
            if (
                _valid_symbol(symbol)
                and str(row.get("status", "")) == "TRADING"
                and str(row.get("contractType", "")) == "PERPETUAL"
                and str(row.get("quoteAsset", "")) == "USDT"
                and str(row.get("marginAsset", "")) == "USDT"
            ):
                result.append(symbol)
        return tuple(dict.fromkeys(result))

    def _refresh(self, client: BinancePublicClient) -> dict[str, Any]:
        exchange_info = client.get_exchange_info()
        all_symbols = self._contract_symbols(exchange_info)
        allowed = set(all_symbols)
        tickers = client.get_all_tickers_24h()
        volumes: dict[str, float] = {}
        for ticker in tickers:
            symbol = str(ticker.get("symbol", ""))
            volume = _volume(ticker)
            if symbol in allowed and volume is not None and volume > self.config.universe_quote_volume_min:
                volumes[symbol] = volume
        eligible = tuple(
            symbol for symbol, _ in sorted(volumes.items(), key=lambda item: (-item[1], item[0]))
        )
        if not eligible:
            raise RuntimeError(
                f"动态交易对池为空：没有 U 本位永续合约的 24h quoteVolume 严格大于 {self.config.universe_quote_volume_min:g}"
            )
        self._managed_symbols = all_symbols
        self._eligible_symbols = eligible
        self._quote_volumes = volumes
        self._cursor = self._cursor % len(eligible)
        self._refreshed_at = _now()
        self._last_refresh_monotonic = time.monotonic()
        return exchange_info

    def resolve(self, client: BinancePublicClient, *, force_refresh: bool = False) -> UniverseResolution:
        if not self.dynamic:
            scan = tuple(self.config.symbols)
            return UniverseResolution(
                managed_symbols=scan,
                eligible_symbols=scan,
                scan_symbols=scan,
                quote_volumes={},
                refreshed=False,
                refreshed_at=None,
                cursor=0,
                exchange_info=None,
                errors=(),
            )

        errors: list[str] = []
        refreshed = False
        exchange_info: dict[str, Any] | None = None
        if self._is_due(force_refresh):
            try:
                exchange_info = self._refresh(client)
                refreshed = True
            except Exception as exc:
                errors.append(f"universe refresh: {exc.__class__.__name__}: {exc}")
        if not self._eligible_symbols:
            errors.append("动态交易对池尚未成功建立，禁止开仓")
            return UniverseResolution(
                managed_symbols=self._managed_symbols,
                eligible_symbols=(),
                scan_symbols=(),
                quote_volumes=self._quote_volumes,
                refreshed=refreshed,
                refreshed_at=self._refreshed_at,
                cursor=self._cursor,
                exchange_info=exchange_info,
                errors=tuple(errors),
            )

        size = min(self.config.universe_batch_size, len(self._eligible_symbols))
        start = self._cursor % len(self._eligible_symbols)
        scan = tuple(
            self._eligible_symbols[(start + offset) % len(self._eligible_symbols)]
            for offset in range(size)
        )
        self._cursor = (start + size) % len(self._eligible_symbols)
        return UniverseResolution(
            managed_symbols=self._managed_symbols,
            eligible_symbols=self._eligible_symbols,
            scan_symbols=scan,
            quote_volumes=dict(self._quote_volumes),
            refreshed=refreshed,
            refreshed_at=self._refreshed_at,
            cursor=self._cursor,
            exchange_info=exchange_info,
            errors=tuple(errors),
        )
