"""Small deterministic baseline backtester.

This module is deliberately independent of the network and private client.  It
is a sanity check for the trend/stop model, not a promise of live performance:
fees, slippage and conservative same-bar stop ordering are explicit inputs.
The live runner remains the source of truth for exchange filters and fills.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from .models import Candle


@dataclass(frozen=True)
class BacktestConfig:
    initial_equity: float = 1000.0
    notional_pct: float = 0.2
    stop_loss_pct: float = 0.01
    take_profit_pct: float = 0.02
    adaptive_stops_enabled: bool = True
    atr_period: int = 14
    atr_stop_multiplier: float = 1.5
    risk_reward_ratio: float = 2.0
    max_adaptive_stop_loss_pct: float = 0.05
    max_adaptive_take_profit_pct: float = 0.2
    fee_rate: float = 0.0004
    slippage_bps: float = 1.0
    fast_period: int = 9
    slow_period: int = 21

    def __post_init__(self) -> None:
        if self.initial_equity <= 0:
            raise ValueError("initial_equity must be positive")
        if not 0 < self.notional_pct <= 1:
            raise ValueError("notional_pct must be in (0, 1]")
        if not 0 < self.stop_loss_pct < 1:
            raise ValueError("stop_loss_pct must be in (0, 1)")
        if not 0 < self.take_profit_pct:
            raise ValueError("take_profit_pct must be positive")
        if self.atr_period < 5:
            raise ValueError("atr_period must be at least 5")
        if self.atr_stop_multiplier <= 0:
            raise ValueError("atr_stop_multiplier must be positive")
        if self.risk_reward_ratio < 1:
            raise ValueError("risk_reward_ratio must be at least 1")
        if self.max_adaptive_stop_loss_pct < self.stop_loss_pct:
            raise ValueError("max_adaptive_stop_loss_pct must cover stop_loss_pct")
        if self.max_adaptive_take_profit_pct < self.take_profit_pct:
            raise ValueError("max_adaptive_take_profit_pct must cover take_profit_pct")
        if self.fee_rate < 0 or self.slippage_bps < 0:
            raise ValueError("fee_rate and slippage_bps cannot be negative")
        if self.fast_period <= 0 or self.slow_period <= self.fast_period:
            raise ValueError("slow_period must be greater than fast_period")


@dataclass(frozen=True)
class BacktestTrade:
    entry_index: int
    exit_index: int
    entry_time_ms: int
    exit_time_ms: int
    direction: str
    entry_price: float
    exit_price: float
    quantity: float
    gross_pnl: float
    fees: float
    pnl: float
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "entryIndex": self.entry_index,
            "exitIndex": self.exit_index,
            "entryTimeMs": self.entry_time_ms,
            "exitTimeMs": self.exit_time_ms,
            "direction": self.direction,
            "entryPrice": self.entry_price,
            "exitPrice": self.exit_price,
            "quantity": self.quantity,
            "grossPnl": self.gross_pnl,
            "fees": self.fees,
            "pnl": self.pnl,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class BacktestResult:
    initial_equity: float
    final_equity: float
    total_return_pct: float
    trade_count: int
    win_rate_pct: float
    max_drawdown_pct: float
    trades: tuple[BacktestTrade, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "initialEquity": self.initial_equity,
            "finalEquity": self.final_equity,
            "totalReturnPct": self.total_return_pct,
            "tradeCount": self.trade_count,
            "winRatePct": self.win_rate_pct,
            "maxDrawdownPct": self.max_drawdown_pct,
            "trades": [trade.to_dict() for trade in self.trades],
        }


def _ema(values: Sequence[float], period: int) -> float | None:
    if len(values) < period:
        return None
    value = sum(values[:period]) / period
    alpha = 2.0 / (period + 1.0)
    for item in values[period:]:
        value = alpha * item + (1.0 - alpha) * value
    return value


def _signal(closes: Sequence[float], config: BacktestConfig) -> str:
    fast = _ema(closes, config.fast_period)
    slow = _ema(closes, config.slow_period)
    if fast is None or slow is None or not closes:
        return "FLAT"
    close = closes[-1]
    if fast > slow and close >= fast:
        return "LONG"
    if fast < slow and close <= fast:
        return "SHORT"
    return "FLAT"


def _adaptive_exit_distances(
    candles: Sequence[Candle],
    index: int,
    config: BacktestConfig,
) -> tuple[float, float]:
    fixed_stop = config.stop_loss_pct
    fixed_target = config.take_profit_pct
    if not config.adaptive_stops_enabled or index + 1 < config.atr_period:
        return fixed_stop, fixed_target
    window = candles[index - config.atr_period + 1 : index + 1]
    true_ranges: list[float] = []
    previous_close: float | None = None
    for candle in window:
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
    close = float(candles[index].close)
    if not true_ranges or close <= 0:
        return fixed_stop, fixed_target
    atr_pct = sum(true_ranges) / len(true_ranges) / close
    # Keep the backtest aligned with live execution: a valid ATR observation
    # is the primary distance, while the configured percentages are only the
    # no-ATR fallback.  The ceilings still cap unusually noisy observations.
    stop = min(atr_pct * config.atr_stop_multiplier, config.max_adaptive_stop_loss_pct)
    target = min(stop * config.risk_reward_ratio, config.max_adaptive_take_profit_pct)
    return stop, target


def run_backtest(candles: Sequence[Candle], config: BacktestConfig | None = None) -> BacktestResult:
    """Run the dependency-free baseline on one ordered candle series.

    Entries use the current close as a conservative signal reference.  A bar
    that touches both stop and target exits at the stop first because intrabar
    ordering is unknown.  Any open position is closed at the final close.
    """

    settings = config or BacktestConfig()
    if not candles:
        return BacktestResult(
            settings.initial_equity,
            settings.initial_equity,
            0.0,
            0,
            0.0,
            0.0,
            (),
        )
    closes: list[float] = []
    equity = float(settings.initial_equity)
    peak = equity
    max_drawdown = 0.0
    slip = settings.slippage_bps / 10_000.0
    position: dict[str, Any] | None = None
    trades: list[BacktestTrade] = []

    def close_position(index: int, raw_exit: float, reason: str) -> None:
        nonlocal equity, position, peak, max_drawdown
        if position is None:
            return
        direction = position["direction"]
        exit_price = raw_exit * (1.0 - slip if direction == "LONG" else 1.0 + slip)
        entry_price = float(position["entryPrice"])
        quantity = float(position["quantity"])
        gross = (
            (exit_price - entry_price) * quantity
            if direction == "LONG"
            else (entry_price - exit_price) * quantity
        )
        fees = (entry_price * quantity + exit_price * quantity) * settings.fee_rate
        pnl = gross - fees
        equity += pnl
        peak = max(peak, equity)
        if peak > 0:
            max_drawdown = max(max_drawdown, max(0.0, (peak - equity) / peak))
        candle = candles[index]
        trades.append(
            BacktestTrade(
                entry_index=int(position["entryIndex"]),
                exit_index=index,
                entry_time_ms=int(position["entryTimeMs"]),
                exit_time_ms=candle.close_time_ms,
                direction=direction,
                entry_price=entry_price,
                exit_price=exit_price,
                quantity=quantity,
                gross_pnl=gross,
                fees=fees,
                pnl=pnl,
                reason=reason,
            )
        )
        position = None

    for index, candle in enumerate(candles):
        close = float(candle.close)
        if close <= 0:
            continue
        closes.append(close)
        signal = _signal(closes, settings)
        closed_this_bar = False
        if position is not None:
            direction = position["direction"]
            stop = float(position["stop"])
            target = float(position["target"])
            if direction == "LONG":
                if candle.low <= stop:
                    close_position(index, stop, "stop_loss")
                    closed_this_bar = True
                elif candle.high >= target:
                    close_position(index, target, "take_profit")
                    closed_this_bar = True
            else:
                if candle.high >= stop:
                    close_position(index, stop, "stop_loss")
                    closed_this_bar = True
                elif candle.low <= target:
                    close_position(index, target, "take_profit")
                    closed_this_bar = True
            if not closed_this_bar and signal in {"LONG", "SHORT"} and signal != direction:
                close_position(index, close, "signal_reverse")
                closed_this_bar = True

        if position is None and not closed_this_bar and signal in {"LONG", "SHORT"}:
            entry_price = close * (1.0 + slip if signal == "LONG" else 1.0 - slip)
            quantity = (equity * settings.notional_pct) / entry_price
            if quantity > 0:
                stop_distance, target_distance = _adaptive_exit_distances(candles, index, settings)
                if signal == "LONG":
                    stop = entry_price * (1.0 - stop_distance)
                    target = entry_price * (1.0 + target_distance)
                else:
                    stop = entry_price * (1.0 + stop_distance)
                    target = entry_price * (1.0 - target_distance)
                position = {
                    "entryIndex": index,
                    "entryTimeMs": candle.open_time_ms,
                    "direction": signal,
                    "entryPrice": entry_price,
                    "quantity": quantity,
                    "stop": stop,
                    "target": target,
                }

    if position is not None:
        close_position(len(candles) - 1, float(candles[-1].close), "end_of_data")
    wins = sum(1 for trade in trades if trade.pnl > 0)
    return BacktestResult(
        initial_equity=float(settings.initial_equity),
        final_equity=equity,
        total_return_pct=(equity / settings.initial_equity - 1.0) * 100.0,
        trade_count=len(trades),
        win_rate_pct=(wins / len(trades) * 100.0) if trades else 0.0,
        max_drawdown_pct=max_drawdown * 100.0,
        trades=tuple(trades),
    )
