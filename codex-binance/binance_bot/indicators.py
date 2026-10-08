"""Small dependency-free indicator and baseline signal implementation."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from .models import Candle, Signal


def ema(values: Sequence[float], period: int) -> float | None:
    if period <= 0 or len(values) < period:
        return None
    result = sum(values[:period]) / period
    alpha = 2.0 / (period + 1.0)
    for value in values[period:]:
        result = alpha * value + (1.0 - alpha) * result
    return result


def _stdev(values: Iterable[float]) -> float:
    numbers = list(values)
    if len(numbers) < 2:
        return 0.0
    mean = sum(numbers) / len(numbers)
    return math.sqrt(sum((value - mean) ** 2 for value in numbers) / (len(numbers) - 1))


def interval_indicators(
    candles: Sequence[Candle],
    *,
    fast_period: int = 9,
    slow_period: int = 21,
    atr_period: int = 14,
) -> dict[str, Any]:
    closes = [candle.close for candle in candles]
    if not closes:
        return {"status": "insufficient_data", "count": 0}
    fast = ema(closes, fast_period)
    slow = ema(closes, slow_period)
    returns = [closes[index] / closes[index - 1] - 1.0 for index in range(1, len(closes)) if closes[index - 1]]
    momentum = closes[-1] / closes[0] - 1.0 if closes[0] else 0.0
    true_ranges: list[float] = []
    previous_close: float | None = None
    for candle in candles:
        if previous_close is None:
            true_range = candle.high - candle.low
        else:
            true_range = max(
                candle.high - candle.low,
                abs(candle.high - previous_close),
                abs(candle.low - previous_close),
            )
        true_ranges.append(max(0.0, true_range))
        previous_close = candle.close
    atr: float | None = None
    if len(true_ranges) >= atr_period:
        atr = sum(true_ranges[-atr_period:]) / atr_period
    atr_pct = (atr / closes[-1] * 100.0) if atr is not None and closes[-1] > 0 else None
    result: dict[str, Any] = {
        "status": "ok" if fast is not None and slow is not None else "insufficient_data",
        "count": len(candles),
        "lastClose": closes[-1],
        "momentumPct": momentum * 100.0,
        "returnVolatilityPct": _stdev(returns) * 100.0,
        "atr": atr,
        "atrPct": atr_pct,
        "atrPeriod": atr_period,
        "emaFast": fast,
        "emaSlow": slow,
    }
    if fast is None or slow is None:
        result["trend"] = "UNKNOWN"
    elif fast > slow and closes[-1] >= fast:
        result["trend"] = "LONG"
    elif fast < slow and closes[-1] <= fast:
        result["trend"] = "SHORT"
    else:
        result["trend"] = "FLAT"
    return result


def compute_indicators(
    candles_by_interval: Mapping[str, Sequence[Candle]],
    *,
    atr_period: int = 14,
) -> dict[str, dict[str, Any]]:
    return {
        interval: interval_indicators(candles, atr_period=atr_period)
        for interval, candles in candles_by_interval.items()
    }


def _true_ranges(candles: Sequence[Candle]) -> list[float]:
    ranges: list[float] = []
    previous_close: float | None = None
    for candle in candles:
        if previous_close is None:
            value = candle.high - candle.low
        else:
            value = max(
                candle.high - candle.low,
                abs(candle.high - previous_close),
                abs(candle.low - previous_close),
            )
        ranges.append(max(0.0, value))
        previous_close = candle.close
    return ranges


def _average_true_range(candles: Sequence[Candle], period: int) -> float | None:
    if period <= 0 or len(candles) < period:
        return None
    ranges = _true_ranges(candles)
    if len(ranges) < period:
        return None
    value = sum(ranges[-period:]) / period
    return value if math.isfinite(value) and value > 0.0 else None


def atr_breakout_signal(
    symbol: str,
    candles_by_interval: Mapping[str, Sequence[Candle]],
    *,
    current_price: float | int | str | None,
    interval: str = "15m",
    short_period: int = 20,
    long_period: int = 50,
    multiplier: float = 2.5,
    filter_ratio: float = 1.0,
) -> Signal:
    """Generate a volatility-compression ATR breakout signal.

    ATR is calculated only from completed candles, while the latest candle's
    open is safe to use even when that candle is still forming.  A long
    trigger is ``anchor.open + multiplier * ATR(short)`` and a short trigger
    is the symmetric level below the open.  Entries are allowed only while
    ``ATR(short) < ATR(long) * filter_ratio``; once short-term volatility has
    expanded to the long-term level, the signal is flat and the exchange-side
    protections manage existing positions.

    This keeps the same ATR measurement for entry and volatility filtering;
    the risk engine consumes the resulting signal while its adaptive stop and
    target use the same market volatility context for exits.
    """

    interval_key = str(interval or "15m").lower()
    rows = candles_by_interval.get(interval_key)
    if not rows:
        return Signal(symbol, "FLAT", 0.0, f"ATR突破缺少 {interval_key} K线")
    # Binance returns the currently forming candle in the kline response.  Its
    # open is already fixed and is the point of initiation; exclude the
    # in-progress range from both ATR calculations to avoid look-ahead bias.
    closed = tuple(rows[:-1]) if len(rows) >= 2 else tuple(rows)
    if len(closed) < max(int(short_period), int(long_period)) + 1:
        return Signal(
            symbol,
            "FLAT",
            0.0,
            f"ATR突破数据不足 {len(closed)}/{max(int(short_period), int(long_period)) + 1}",
        )
    try:
        short_value = _average_true_range(closed, int(short_period))
        long_value = _average_true_range(closed, int(long_period))
        multiplier_value = float(multiplier)
        ratio_limit = float(filter_ratio)
        price = float(current_price) if current_price is not None else float(closed[-1].close)
    except (TypeError, ValueError, ArithmeticError):
        return Signal(symbol, "FLAT", 0.0, "ATR突破参数或价格无效")
    if (
        short_value is None
        or long_value is None
        or not math.isfinite(price)
        or price <= 0.0
        or not math.isfinite(multiplier_value)
        or multiplier_value <= 0.0
        or not math.isfinite(ratio_limit)
        or ratio_limit <= 0.0
    ):
        return Signal(symbol, "FLAT", 0.0, "ATR突破无法计算有效波动率")

    volatility_ratio = short_value / long_value if long_value > 0.0 else math.inf
    anchor = rows[-1]
    long_level = anchor.open + multiplier_value * short_value
    short_level = anchor.open - multiplier_value * short_value
    detail = (
        f"{interval_key} 开盘 {anchor.open:.10g}，ATR{short_period} {short_value:.10g}，"
        f"ATR{long_period} {long_value:.10g}，比值 {volatility_ratio:.3f}，"
        f"突破位 {long_level:.10g}/{short_level:.10g}，现价 {price:.10g}"
    )
    metadata: dict[str, Any] = {
        "strategy": "atr_breakout",
        "interval": interval_key,
        "shortPeriod": int(short_period),
        "longPeriod": int(long_period),
        "multiplier": multiplier_value,
        "filterRatio": ratio_limit,
        "shortAtr": short_value,
        "longAtr": long_value,
        "volatilityRatio": volatility_ratio,
        "anchorOpen": anchor.open,
        "longLevel": long_level,
        "shortLevel": short_level,
        "currentPrice": price,
        "anchorHigh": anchor.high,
        "anchorLow": anchor.low,
    }
    if volatility_ratio >= ratio_limit:
        return Signal(
            symbol,
            "FLAT",
            0.0,
            f"ATR扩张过滤（短/长 {volatility_ratio:.3f}≥{ratio_limit:.3f}）；{detail}",
            metadata={**metadata, "filterPassed": False, "triggered": False},
        )

    compression_bonus = min(0.2, max(0.0, (ratio_limit - volatility_ratio) / max(ratio_limit, 1e-9) * 0.4))
    long_intrabar = anchor.high >= long_level
    short_intrabar = anchor.low <= short_level
    if price >= long_level or long_intrabar:
        breakout_price = max(price, anchor.high if long_intrabar else price)
        distance_bonus = min(0.15, max(0.0, (breakout_price - long_level) / short_value * 0.08))
        strength = min(1.0, 0.65 + compression_bonus + distance_bonus)
        return Signal(
            symbol,
            "LONG",
            strength,
            f"ATR压缩后向上突破（盘中触及突破位）；{detail}",
            metadata={
                **metadata,
                "filterPassed": True,
                "triggered": True,
                "triggeredBy": "last_price" if price >= long_level else "anchor_high",
                "breakoutExtreme": breakout_price,
            },
        )
    if price <= short_level or short_intrabar:
        breakout_price = min(price, anchor.low if short_intrabar else price)
        distance_bonus = min(0.15, max(0.0, (short_level - breakout_price) / short_value * 0.08))
        strength = min(1.0, 0.65 + compression_bonus + distance_bonus)
        return Signal(
            symbol,
            "SHORT",
            strength,
            f"ATR压缩后向下突破（盘中触及突破位）；{detail}",
            metadata={
                **metadata,
                "filterPassed": True,
                "triggered": True,
                "triggeredBy": "last_price" if price <= short_level else "anchor_low",
                "breakoutExtreme": breakout_price,
            },
        )
    return Signal(
        symbol,
        "FLAT",
        0.0,
        f"ATR压缩但尚未触发突破；{detail}",
        metadata={**metadata, "filterPassed": True, "triggered": False},
    )


def baseline_signal(
    symbol: str,
    indicators: Mapping[str, Mapping[str, Any]],
    *,
    ticker_change_pct: float | None = None,
    extended: Mapping[str, Any] | None = None,
) -> Signal:
    votes = [str(data.get("trend")) for data in indicators.values() if data.get("trend") in {"LONG", "SHORT"}]
    long_votes = votes.count("LONG")
    short_votes = votes.count("SHORT")
    total = len(votes)
    if not total or long_votes == short_votes:
        return Signal(symbol, "FLAT", 0.0, "多周期趋势没有形成方向共振")

    direction = "LONG" if long_votes > short_votes else "SHORT"
    winning = max(long_votes, short_votes)
    margin = winning - min(long_votes, short_votes)
    strength = min(1.0, 0.25 + 0.2 * (margin / total) + 0.1 * (winning / total))
    factor_votes: list[str] = []
    if extended:
        for key in ("topLongShortAccountRatio", "topLongShortPositionRatio", "globalLongShortAccountRatio"):
            rows = extended.get(key)
            if isinstance(rows, list) and rows and isinstance(rows[-1], Mapping):
                try:
                    ratio = float(rows[-1].get("longShortRatio"))
                except (TypeError, ValueError):
                    ratio = 0.0
                if ratio > 1.0:
                    factor_votes.append("LONG")
                elif 0.0 < ratio < 1.0:
                    factor_votes.append("SHORT")
        rows = extended.get("takerLongShortRatio")
        if isinstance(rows, list) and rows and isinstance(rows[-1], Mapping):
            try:
                ratio = float(rows[-1].get("buySellRatio"))
            except (TypeError, ValueError):
                ratio = 0.0
            if ratio > 1.0:
                factor_votes.append("LONG")
            elif 0.0 < ratio < 1.0:
                factor_votes.append("SHORT")
    if factor_votes:
        factor_direction = "LONG" if factor_votes.count("LONG") > factor_votes.count("SHORT") else "SHORT"
        if factor_votes.count("LONG") == factor_votes.count("SHORT"):
            factor_direction = "FLAT"
        if factor_direction != "FLAT" and factor_direction != direction:
            return Signal(symbol, "FLAT", 0.0, f"趋势方向 {direction} 与大户/主动成交方向 {factor_direction} 冲突")
        if factor_direction == direction:
            strength = min(1.0, strength + 0.15)
    if ticker_change_pct is not None:
        aligned = (direction == "LONG" and ticker_change_pct > 0) or (direction == "SHORT" and ticker_change_pct < 0)
        if aligned:
            strength = min(1.0, strength + 0.1)
    reason = f"趋势投票 {long_votes} 多/{short_votes} 空"
    if factor_votes:
        reason += f"，因子投票 {factor_votes.count('LONG')} 多/{factor_votes.count('SHORT')} 空"
    if ticker_change_pct is not None:
        reason += f"，24h变动 {ticker_change_pct:.3f}%"
    return Signal(symbol, direction, strength, reason)
