"""Data models used by the public-data dry-run pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def isoformat(dt: datetime | None = None) -> str:
    return (dt or utc_now()).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class Candle:
    open_time_ms: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    close_time_ms: int
    quote_volume: float
    trades: int

    @classmethod
    def from_binance_row(cls, row: list[Any] | tuple[Any, ...]) -> "Candle":
        if len(row) < 9:
            raise ValueError("K 线行字段不足")
        return cls(
            open_time_ms=int(row[0]),
            open=float(row[1]),
            high=float(row[2]),
            low=float(row[3]),
            close=float(row[4]),
            volume=float(row[5]),
            close_time_ms=int(row[6]),
            quote_volume=float(row[7]),
            trades=int(row[8]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "openTimeMs": self.open_time_ms,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": self.volume,
            "closeTimeMs": self.close_time_ms,
            "quoteVolume": self.quote_volume,
            "trades": self.trades,
        }


@dataclass(frozen=True)
class MarketSnapshot:
    symbol: str
    collected_at: str
    candles: Mapping[str, tuple[Candle, ...]]
    ticker: Mapping[str, Any]
    premium: Mapping[str, Any]
    open_interest: Mapping[str, Any]
    indicators: Mapping[str, Mapping[str, Any]]
    source_errors: tuple[str, ...] = ()
    extended: Mapping[str, Any] = field(default_factory=dict)
    source_warnings: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        return not self.source_errors and bool(self.candles) and bool(self.ticker)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "collectedAt": self.collected_at,
            "candles": {
                interval: [candle.to_dict() for candle in rows]
                for interval, rows in self.candles.items()
            },
            "ticker": dict(self.ticker),
            "premium": dict(self.premium),
            "openInterest": dict(self.open_interest),
            "indicators": {key: dict(value) for key, value in self.indicators.items()},
            "sourceErrors": list(self.source_errors),
            "extended": dict(self.extended),
            "sourceWarnings": list(self.source_warnings),
            "complete": self.complete,
        }

    def summary(self) -> dict[str, Any]:
        latest_close = None
        for rows in self.candles.values():
            if rows:
                latest_close = rows[-1].close
                break
        return {
            "symbol": self.symbol,
            "collectedAt": self.collected_at,
            "complete": self.complete,
            "intervalCounts": {interval: len(rows) for interval, rows in self.candles.items()},
            "latestClose": latest_close,
            "ticker": dict(self.ticker),
            "premium": dict(self.premium),
            "openInterest": dict(self.open_interest),
            "indicators": {key: dict(value) for key, value in self.indicators.items()},
            "sourceErrors": list(self.source_errors),
            "extended": dict(self.extended),
            "sourceWarnings": list(self.source_warnings),
        }


@dataclass(frozen=True)
class Signal:
    symbol: str
    direction: str
    strength: float
    reason: str
    generated_at: str = field(default_factory=isoformat)
    expires_at: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        result = {
            "symbol": self.symbol,
            "direction": self.direction,
            "strength": round(float(self.strength), 6),
            "reason": self.reason,
            "generatedAt": self.generated_at,
            "expiresAt": self.expires_at,
        }
        if self.metadata:
            result["metadata"] = dict(self.metadata)
        return result
