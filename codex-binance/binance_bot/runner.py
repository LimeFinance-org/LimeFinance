"""One-minute public-data dry-run orchestration."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from .client import BinancePublicClient, PublicMarketData
from .config import AppConfig
from .indicators import atr_breakout_signal, baseline_signal, compute_indicators
from .models import Candle, MarketSnapshot
from .storage import AuditLogger, MarketDataStore, StateStore
from .review import summarize_cycles
from .universe import SymbolUniverse


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _float_field(data: dict[str, Any], key: str) -> float | None:
    value = data.get(key)
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _normalize_snapshot(
    symbol: str,
    data: PublicMarketData,
    *,
    max_age_seconds: int = 180,
    atr_period: int = 14,
) -> MarketSnapshot:
    candles: dict[str, tuple[Candle, ...]] = {}
    parse_errors = list(data.errors)
    for interval, rows in data.candles.items():
        parsed: list[Candle] = []
        for row in rows:
            try:
                parsed.append(Candle.from_binance_row(row))
            except (TypeError, ValueError) as exc:
                parse_errors.append(f"klines[{interval}] parse: {exc}")
        if parsed:
            candles[interval] = tuple(parsed)
    indicators = compute_indicators(candles, atr_period=atr_period)
    ticker = {
        "symbol": data.ticker.get("symbol", symbol),
        "lastPrice": _float_field(data.ticker, "lastPrice"),
        "priceChangePercent": _float_field(data.ticker, "priceChangePercent"),
        "volume": _float_field(data.ticker, "volume"),
        "quoteVolume": _float_field(data.ticker, "quoteVolume"),
        "closeTime": data.ticker.get("closeTime"),
    }
    close_time = ticker.get("closeTime")
    try:
        if close_time is not None:
            age_ms = int(datetime.now(timezone.utc).timestamp() * 1000) - int(close_time)
            if age_ms > max_age_seconds * 1000:
                parse_errors.append(f"ticker 数据陈旧 {age_ms / 1000:.1f}s")
    except (TypeError, ValueError):
        parse_errors.append("ticker closeTime 无法校验")
    premium = {
        "markPrice": _float_field(data.premium, "markPrice"),
        "indexPrice": _float_field(data.premium, "indexPrice"),
        "lastFundingRate": _float_field(data.premium, "lastFundingRate"),
        "nextFundingTime": data.premium.get("nextFundingTime"),
        "time": data.premium.get("time"),
    }
    open_interest = {
        "openInterest": _float_field(data.open_interest, "openInterest"),
        "time": data.open_interest.get("time"),
        "symbol": data.open_interest.get("symbol", symbol),
    }
    return MarketSnapshot(
        symbol=symbol,
        collected_at=_now_iso(),
        candles=candles,
        ticker=ticker,
        premium=premium,
        open_interest=open_interest,
        indicators=indicators,
        source_errors=tuple(parse_errors),
        extended=data.extended,
        source_warnings=data.extended_errors,
    )


class FailureTracker:
    def __init__(self, threshold: int) -> None:
        self.threshold = threshold
        self.consecutive_failures = 0

    def observe_cycle(self, success: bool) -> None:
        self.consecutive_failures = 0 if success else self.consecutive_failures + 1

    @property
    def safe_mode(self) -> bool:
        return self.consecutive_failures >= self.threshold


def fetch_market_data_batch(
    client: BinancePublicClient,
    symbols: tuple[str, ...],
    intervals: tuple[str, ...],
    limit: int,
    *,
    include_extended: bool,
    workers: int,
) -> tuple[dict[str, PublicMarketData], dict[str, Exception]]:
    """Fetch a bounded symbol batch concurrently while preserving result order.

    Concurrency changes latency, not request count or endpoint selection.  A
    small bounded pool keeps a 50-symbol rotation inside the 60-second loop;
    callers still handle each symbol independently and fail closed on errors.
    """

    # The all-symbol ticker and premium endpoints reduce the per-symbol
    # request count substantially.  K-lines and open interest remain
    # symbol-scoped, but the two bulk snapshots are sufficient for the signal
    # price/change and funding context used by every market snapshot.
    ticker_by_symbol: dict[str, dict[str, Any]] = {}
    premium_by_symbol: dict[str, dict[str, Any]] = {}
    get_all_tickers = getattr(client, "get_all_tickers_24h", None)
    if callable(get_all_tickers):
        try:
            rows = get_all_tickers()
            if isinstance(rows, list):
                ticker_by_symbol = {
                    str(row.get("symbol")): dict(row)
                    for row in rows
                    if isinstance(row, dict) and row.get("symbol")
                }
        except Exception:
            # Fall back to symbol-scoped ticker calls; the per-symbol worker
            # still records the precise failure in that symbol's snapshot.
            ticker_by_symbol = {}
    get_all_premium = getattr(client, "get_all_premium_index", None)
    if callable(get_all_premium):
        try:
            rows = get_all_premium()
            if isinstance(rows, list):
                premium_by_symbol = {
                    str(row.get("symbol")): dict(row)
                    for row in rows
                    if isinstance(row, dict) and row.get("symbol")
                }
        except Exception:
            premium_by_symbol = {}

    def fetch(symbol: str) -> PublicMarketData:
        kwargs: dict[str, Any] = {"include_extended": include_extended}
        if symbol in ticker_by_symbol:
            kwargs["ticker_override"] = ticker_by_symbol[symbol]
        if symbol in premium_by_symbol:
            kwargs["premium_override"] = premium_by_symbol[symbol]
        try:
            return client.fetch_market_data(symbol, intervals, limit, **kwargs)
        except TypeError as exc:
            # Small test doubles and older compatible clients may not expose
            # the optional bulk-snapshot overrides.  Preserve compatibility
            # without hiding other TypeErrors from their implementation.
            if "unexpected keyword" not in str(exc) and "keyword argument" not in str(exc):
                raise
            return client.fetch_market_data(
                symbol,
                intervals,
                limit,
                include_extended=include_extended,
            )

    results: dict[str, PublicMarketData] = {}
    failures: dict[str, Exception] = {}
    if not symbols:
        return results, failures
    if workers <= 1 or len(symbols) == 1:
        for symbol in symbols:
            try:
                results[symbol] = fetch(symbol)
            except Exception as exc:  # callers record a sanitized symbol error
                failures[symbol] = exc
        return results, failures

    with ThreadPoolExecutor(max_workers=min(workers, len(symbols)), thread_name_prefix="market") as pool:
        futures = {symbol: pool.submit(fetch, symbol) for symbol in symbols}
        for symbol in symbols:
            try:
                results[symbol] = futures[symbol].result()
            except Exception as exc:  # callers record a sanitized symbol error
                failures[symbol] = exc
    return results, failures


class DryRunRunner:
    """Collect signals but never creates an order or private API request."""

    def __init__(
        self,
        config: AppConfig,
        client: BinancePublicClient,
        audit_logger: AuditLogger,
        market_store: MarketDataStore,
        state_store: StateStore,
    ) -> None:
        self.config = config
        self.client = client
        self.audit_logger = audit_logger
        self.market_store = market_store
        self.state_store = state_store
        self.failures = FailureTracker(config.consecutive_failure_threshold)
        self.universe = SymbolUniverse(config, state_store)

    def run_once(self) -> dict[str, Any]:
        started_at = _now_iso()
        cycle_id = uuid.uuid4().hex
        snapshots: list[MarketSnapshot] = []
        signals: list[dict[str, Any]] = []
        actions: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        resolution = self.universe.resolve(self.client)
        errors.extend({"symbol": "__universe__", "error": item} for item in resolution.errors)

        market_results, market_failures = fetch_market_data_batch(
            self.client,
            resolution.scan_symbols,
            self.config.intervals,
            self.config.kline_limit,
            include_extended=self.config.collect_extended_public_data,
            workers=self.config.market_data_workers,
        )
        for symbol in resolution.scan_symbols:
            try:
                if symbol in market_failures:
                    raise market_failures[symbol]
                raw = market_results[symbol]
                snapshot = _normalize_snapshot(
                    symbol,
                    raw,
                    max_age_seconds=self.config.max_data_age_seconds,
                    atr_period=self.config.atr_period,
                )
                snapshots.append(snapshot)
                self.market_store.save_snapshot(snapshot.to_dict())
                ticker_change = _float_field(dict(snapshot.ticker), "priceChangePercent")
                if self.config.atr_breakout_enabled:
                    signal = atr_breakout_signal(
                        symbol,
                        snapshot.candles,
                        current_price=_float_field(dict(snapshot.ticker), "lastPrice"),
                        interval=self.config.atr_breakout_interval,
                        short_period=self.config.atr_breakout_short_period,
                        long_period=self.config.atr_breakout_long_period,
                        multiplier=self.config.atr_breakout_multiplier,
                        filter_ratio=self.config.atr_breakout_filter_ratio,
                    )
                else:
                    signal = baseline_signal(
                        symbol,
                        snapshot.indicators,
                        ticker_change_pct=ticker_change,
                        extended=snapshot.extended,
                    )
                signals.append(signal.to_dict())
                if signal.direction != "FLAT":
                    actions.append(
                        {
                            "type": "would_open",
                            "execution": "dry_run",
                            "symbol": symbol,
                            "direction": signal.direction,
                            "strength": signal.strength,
                            "submitted": False,
                            "reason": "仅公开行情扫描；账户/持仓未鉴权，且本阶段禁止下单",
                        }
                    )
                if snapshot.source_errors:
                    errors.extend({"symbol": symbol, "error": item} for item in snapshot.source_errors)
            except Exception as exc:  # keep one symbol failure from stopping other symbols
                errors.append({"symbol": symbol, "error": f"{exc.__class__.__name__}: {exc}"})

        cycle_success = bool(snapshots) and not errors
        self.failures.observe_cycle(cycle_success)
        safe_mode = self.failures.safe_mode or bool(errors)
        open_allowed = False  # no account/position check and no private API in this increment
        state = self.state_store.read()
        state["lastCycleAt"] = started_at
        state["lastCycleId"] = cycle_id
        state["lastSignals"] = signals
        state["openAllowed"] = open_allowed
        state["safeMode"] = safe_mode
        state["symbolUniverse"] = resolution.state(mode=self.config.symbol_universe_mode)
        self.state_store.write(state)

        record: dict[str, Any] = {
            "cycleId": cycle_id,
            "startedAt": started_at,
            "finishedAt": _now_iso(),
            "mode": "public-dry-run",
            "config": self.config.safe_summary(),
            "symbolUniverse": resolution.summary(
                mode=self.config.symbol_universe_mode,
                threshold=self.config.universe_quote_volume_min,
                batch_size=self.config.universe_batch_size,
            ),
            "performanceSummary": summarize_cycles(self.config.log_dir, max_records=200),
            "account": {"status": "unavailable", "openAllowed": False},
            "positions": {"status": "not_checked", "count": 0},
            "safeMode": safe_mode,
            "consecutiveFailures": self.failures.consecutive_failures,
            "snapshots": [snapshot.summary() for snapshot in snapshots],
            "signals": signals,
            "actions": actions,
            "errors": errors,
        }
        self.audit_logger.log_cycle(record)
        return record

    def run_forever(self) -> None:
        next_run = time.monotonic()
        while True:
            self.run_once()
            next_run += self.config.loop_interval_seconds
            now = time.monotonic()
            if next_run <= now:
                next_run = now + self.config.loop_interval_seconds
            delay = max(0.0, next_run - now)
            if delay:
                time.sleep(delay)
