"""Official Binance USD-M public REST client.

This module intentionally contains no order, account, leverage, or signing
method.  The first increment is public-data-only and cannot place trades.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


class BinanceAPIError(RuntimeError):
    """A sanitized public REST error."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: int | None = None,
        unknown_execution: bool = False,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.unknown_execution = unknown_execution


class MarketDataError(RuntimeError):
    """Raised when the public response cannot be normalized."""


@dataclass(frozen=True)
class PublicMarketData:
    candles: dict[str, list[list[Any]]]
    ticker: dict[str, Any]
    premium: dict[str, Any]
    open_interest: dict[str, Any]
    errors: tuple[str, ...]
    extended: dict[str, Any] = field(default_factory=dict)
    extended_errors: tuple[str, ...] = ()


class BinancePublicClient:
    """Minimal retrying client for official public futures endpoints."""

    RETRYABLE_HTTP = frozenset({418, 429, 500, 502, 503, 504})

    def __init__(
        self,
        base_url: str = "https://fapi.binance.com",
        *,
        timeout_seconds: float = 10.0,
        max_retries: int = 2,
        backoff_seconds: float = 0.5,
        opener: Callable[..., Any] = urlopen,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.backoff_seconds = backoff_seconds
        self._opener = opener

    def _get(self, path: str, params: Mapping[str, Any]) -> Any:
        query = urlencode({key: value for key, value in params.items() if value is not None})
        url = f"{self.base_url}{path}"
        if query:
            url = f"{url}?{query}"
        request = Request(
            url,
            headers={
                "Accept": "application/json",
                "User-Agent": "LimeFinance-dry-run/0.1",
            },
            method="GET",
        )
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            retry_after_seconds: float | None = None
            try:
                with self._opener(request, timeout=self.timeout_seconds) as response:
                    raw = response.read()
                try:
                    return json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    raise BinanceAPIError("接口返回不是有效 JSON") from None
            except HTTPError as exc:
                body = b""
                try:
                    body = exc.read()
                except OSError:
                    pass
                code: int | None = None
                try:
                    parsed = json.loads(body.decode("utf-8"))
                    if isinstance(parsed, dict) and isinstance(parsed.get("code"), int):
                        code = parsed["code"]
                except (UnicodeDecodeError, json.JSONDecodeError):
                    pass
                last_error = BinanceAPIError(
                    f"公开接口 HTTP {exc.code}" + (f" code={code}" if code is not None else ""),
                    status=exc.code,
                    code=code,
                )
                try:
                    header = exc.headers.get("Retry-After") if exc.headers else None
                    retry_after_seconds = float(header) if header is not None else None
                except (TypeError, ValueError):
                    retry_after_seconds = None
                if exc.code not in self.RETRYABLE_HTTP or attempt >= self.max_retries:
                    raise last_error
            except (URLError, TimeoutError, OSError) as exc:
                last_error = BinanceAPIError(f"公开接口网络错误: {exc.__class__.__name__}")
                if attempt >= self.max_retries:
                    raise last_error from None
            if attempt < self.max_retries:
                time.sleep(
                    min(
                        max(0.0, retry_after_seconds) if retry_after_seconds is not None else self.backoff_seconds * (2**attempt),
                        10.0,
                    )
                )
        raise last_error or BinanceAPIError("公开接口请求失败")

    def get_klines(self, symbol: str, interval: str, limit: int) -> list[list[Any]]:
        result = self._get("/fapi/v1/klines", {"symbol": symbol, "interval": interval, "limit": limit})
        if not isinstance(result, list) or not all(isinstance(row, list) for row in result):
            raise MarketDataError(f"{symbol} {interval} K 线响应结构无效")
        return result

    def get_ticker_24h(self, symbol: str) -> dict[str, Any]:
        result = self._get("/fapi/v1/ticker/24hr", {"symbol": symbol})
        if not isinstance(result, dict):
            raise MarketDataError(f"{symbol} 24h ticker 响应结构无效")
        return result

    def get_all_tickers_24h(self) -> list[dict[str, Any]]:
        """Return the official 24h ticker snapshot for every futures symbol."""

        result = self._get("/fapi/v1/ticker/24hr", {})
        if not isinstance(result, list):
            raise MarketDataError("全市场 24h ticker 响应结构无效")
        return [item for item in result if isinstance(item, dict)]

    def get_premium_index(self, symbol: str) -> dict[str, Any]:
        result = self._get("/fapi/v1/premiumIndex", {"symbol": symbol})
        if not isinstance(result, dict):
            raise MarketDataError(f"{symbol} premiumIndex 响应结构无效")
        return result

    def get_all_premium_index(self) -> list[dict[str, Any]]:
        """Return the mark/funding snapshot for all USDⓈ-M symbols."""

        result = self._get("/fapi/v1/premiumIndex", {})
        if not isinstance(result, list):
            raise MarketDataError("全市场 premiumIndex 响应结构无效")
        return [item for item in result if isinstance(item, dict)]

    def get_open_interest(self, symbol: str) -> dict[str, Any]:
        result = self._get("/fapi/v1/openInterest", {"symbol": symbol})
        if not isinstance(result, dict):
            raise MarketDataError(f"{symbol} openInterest 响应结构无效")
        return result

    def get_exchange_info(self) -> dict[str, Any]:
        result = self._get("/fapi/v1/exchangeInfo", {})
        if not isinstance(result, dict):
            raise BinanceAPIError("交易规则响应结构无效")
        return result

    def get_server_time(self) -> int:
        result = self._get("/fapi/v1/time", {})
        if not isinstance(result, dict) or not isinstance(result.get("serverTime"), int):
            raise BinanceAPIError("服务器时间响应结构无效")
        return result["serverTime"]

    def get_public_series(self, path: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        result = self._get(path, params)
        if not isinstance(result, list):
            raise MarketDataError(f"{path} 响应结构无效")
        return [item for item in result if isinstance(item, dict)]

    def fetch_market_data(
        self,
        symbol: str,
        intervals: tuple[str, ...],
        limit: int,
        *,
        include_extended: bool = False,
        ticker_override: dict[str, Any] | None = None,
        premium_override: dict[str, Any] | None = None,
    ) -> PublicMarketData:
        candles: dict[str, list[list[Any]]] = {}
        errors: list[str] = []
        for interval in intervals:
            try:
                candles[interval] = self.get_klines(symbol, interval, limit)
            except (BinanceAPIError, MarketDataError) as exc:
                errors.append(f"klines[{interval}]: {exc}")

        ticker: dict[str, Any] = dict(ticker_override or {})
        if ticker_override is None:
            try:
                ticker = self.get_ticker_24h(symbol)
            except (BinanceAPIError, MarketDataError) as exc:
                errors.append(f"ticker24h: {exc}")

        premium: dict[str, Any] = dict(premium_override or {})
        if premium_override is None:
            try:
                premium = self.get_premium_index(symbol)
            except (BinanceAPIError, MarketDataError) as exc:
                errors.append(f"premiumIndex: {exc}")

        open_interest: dict[str, Any] = {}
        try:
            open_interest = self.get_open_interest(symbol)
        except (BinanceAPIError, MarketDataError) as exc:
            errors.append(f"openInterest: {exc}")

        extended: dict[str, Any] = {}
        extended_errors: list[str] = []
        if include_extended:
            series_requests = {
                "fundingRateHistory": ("/fapi/v1/fundingRate", {"symbol": symbol, "limit": min(limit, 100)}),
                "topLongShortAccountRatio": (
                    "/futures/data/topLongShortAccountRatio",
                    {"symbol": symbol, "period": "5m", "limit": min(limit, 30)},
                ),
                "topLongShortPositionRatio": (
                    "/futures/data/topLongShortPositionRatio",
                    {"symbol": symbol, "period": "5m", "limit": min(limit, 30)},
                ),
                "globalLongShortAccountRatio": (
                    "/futures/data/globalLongShortAccountRatio",
                    {"symbol": symbol, "period": "5m", "limit": min(limit, 30)},
                ),
                "takerLongShortRatio": (
                    "/futures/data/takerlongshortRatio",
                    {"symbol": symbol, "period": "5m", "limit": min(limit, 30)},
                ),
                "openInterestHistory": (
                    "/futures/data/openInterestHist",
                    {"symbol": symbol, "period": "5m", "limit": min(limit, 30)},
                ),
            }
            for name, (path, params) in series_requests.items():
                try:
                    extended[name] = self.get_public_series(path, params)
                except (BinanceAPIError, MarketDataError) as exc:
                    # Extended factors are optional; core market data remains usable.
                    extended_errors.append(f"{name}: {exc}")

        if not candles and not ticker:
            raise MarketDataError(f"{symbol} 没有取得任何可用官方行情数据")
        return PublicMarketData(candles, ticker, premium, open_interest, tuple(errors), extended, tuple(extended_errors))
