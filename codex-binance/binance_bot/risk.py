"""Fail-closed risk gates and position sizing."""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Iterable, Mapping

from .account import AccountSnapshot, PositionSnapshot
from .config import AppConfig
from .exchange_rules import SymbolRules, decimal_string
from .models import Signal


@dataclass(frozen=True)
class RiskDecision:
    allowed: bool
    reasons: tuple[str, ...]
    direction: str
    quantity: Decimal
    notional: Decimal
    entry_price: Decimal
    stop_price: Decimal
    take_profit_price: Decimal
    max_loss_amount: Decimal
    min_entry_notional: float = 0.0
    max_entry_notional: float = 0.0
    allocation_scale: float = 1.0
    stop_loss_pct: float = 0.0
    take_profit_pct: float = 0.0
    exit_model: str = "fixed"
    volatility_pct: float | None = None
    sizing_model: str = "risk_budget"

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reasons": list(self.reasons),
            "direction": self.direction,
            "quantity": decimal_string(self.quantity),
            "notional": decimal_string(self.notional),
            "minEntryNotional": self.min_entry_notional,
            "maxEntryNotional": self.max_entry_notional,
            "allocationScale": self.allocation_scale,
            "entryPrice": decimal_string(self.entry_price),
            "stopPrice": decimal_string(self.stop_price),
            "takeProfitPrice": decimal_string(self.take_profit_price),
            "maxLossAmount": decimal_string(self.max_loss_amount),
            "stopLossPct": self.stop_loss_pct,
            "takeProfitPct": self.take_profit_pct,
            "exitModel": self.exit_model,
            "volatilityPct": self.volatility_pct,
            "sizingModel": self.sizing_model,
        }


class RiskLatch:
    """Hysteresis latch for the account margin circuit breaker."""

    def __init__(self) -> None:
        self.latched = False

    def update(self, margin_ratio_pct: float | None, *, cutoff: float, resume: float) -> bool:
        if margin_ratio_pct is None:
            self.latched = True
        elif margin_ratio_pct >= cutoff:
            self.latched = True
        elif self.latched and margin_ratio_pct < resume:
            self.latched = False
        return self.latched


def _adaptive_exit_distances(
    config: AppConfig,
    indicators: Mapping[str, Mapping[str, Any]] | None,
    *,
    atr_stop_multiplier: float | None = None,
) -> tuple[float, float, str, float | None]:
    """Return volatility-aware stop/target distances as fractions.

    ATR is the primary exit distance whenever a valid market observation is
    available.  In the ATR breakout mode, missing volatility data is not
    replaced with a fixed stop/target: the caller rejects the entry instead.
    This prevents a stale or incomplete market snapshot from silently
    changing the live strategy's exit model.  Fixed percentages remain
    available for configurations that explicitly do not use adaptive exits.
    """

    fixed_stop = float(config.stop_loss_pct)
    fixed_target = float(config.take_profit_pct)
    if not config.adaptive_stops_enabled:
        return fixed_stop, fixed_target, "fixed", None
    if not indicators:
        if config.atr_breakout_enabled:
            return 0.0, 0.0, "atr_unavailable", None
        return fixed_stop, fixed_target, "fixed", None

    preferred = [config.adaptive_stop_interval]
    preferred.extend(
        interval
        for interval in ("15m", "1h", "5m", "1m")
        if interval not in preferred
    )
    volatility_pct: float | None = None
    for interval in preferred:
        item = indicators.get(interval)
        if not isinstance(item, Mapping):
            continue
        try:
            candidate = float(item.get("atrPct"))
        except (TypeError, ValueError):
            continue
        if math.isfinite(candidate) and candidate > 0:
            volatility_pct = candidate
            break
    if volatility_pct is None:
        if config.atr_breakout_enabled:
            return 0.0, 0.0, "atr_unavailable", None
        return fixed_stop, fixed_target, "fixed_no_atr", None

    stop_multiplier = float(config.atr_stop_multiplier)
    if atr_stop_multiplier is not None:
        try:
            candidate = float(atr_stop_multiplier)
        except (TypeError, ValueError):
            candidate = stop_multiplier
        # Runtime learning is only allowed to tighten the configured ATR
        # distance.  A malformed or looser suggestion is ignored.
        if math.isfinite(candidate) and candidate > 0.0:
            stop_multiplier = min(stop_multiplier, candidate)
    observed_stop = volatility_pct / 100.0 * stop_multiplier
    stop = min(observed_stop, float(config.max_adaptive_stop_loss_pct))
    observed_target = stop * float(config.risk_reward_ratio)
    target = min(observed_target, float(config.max_adaptive_take_profit_pct))
    return stop, target, f"atr:{interval}", volatility_pct


class RiskEngine:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.margin_latch = RiskLatch()

    def evaluate_entry(
        self,
        signal: Signal,
        *,
        account: AccountSnapshot | None,
        positions: Iterable[PositionSnapshot],
        rules: SymbolRules | None,
        current_price: Decimal | float | int | None,
        safe_mode: bool,
        reconciliation_freeze: bool,
        peak_equity: float | None = None,
        market_indicators: Mapping[str, Mapping[str, Any]] | None = None,
        reserved_position_count: int = 0,
        reserved_symbols: Iterable[str] = (),
        allocation_scale: float = 1.0,
        min_signal_strength: float | None = None,
        reserved_notional: Decimal | float | int = 0,
        reserved_loss: Decimal | float | int = 0,
        atr_stop_multiplier: float | None = None,
    ) -> RiskDecision:
        reasons: list[str] = []
        try:
            allocation_scale = float(allocation_scale)
        except (TypeError, ValueError):
            allocation_scale = 0.0
        if not math.isfinite(allocation_scale):
            allocation_scale = 0.0
        allocation_scale = min(1.0, max(0.0, allocation_scale))
        try:
            reserved_notional_value = Decimal(str(reserved_notional))
        except (ArithmeticError, ValueError):
            reserved_notional_value = Decimal("0")
        if not reserved_notional_value.is_finite() or reserved_notional_value < 0:
            reserved_notional_value = Decimal("0")
        try:
            reserved_loss_value = Decimal(str(reserved_loss))
        except (ArithmeticError, ValueError):
            reserved_loss_value = Decimal("0")
        if not reserved_loss_value.is_finite() or reserved_loss_value < 0:
            reserved_loss_value = Decimal("0")
        required_signal_strength = self.config.min_signal_strength
        if min_signal_strength is not None:
            try:
                candidate_threshold = float(min_signal_strength)
            except (TypeError, ValueError):
                candidate_threshold = required_signal_strength
            if math.isfinite(candidate_threshold):
                # A feedback controller may tighten the gate, but it may not
                # silently loosen the operator-configured baseline.
                required_signal_strength = min(1.0, max(required_signal_strength, candidate_threshold))
        if allocation_scale <= 0:
            reasons.append("本轮有效信号没有可用持仓槽位")
        direction = signal.direction
        price = Decimal(str(current_price)) if current_price is not None else Decimal("0")
        if direction not in {"LONG", "SHORT"}:
            reasons.append("信号不是可执行方向")
        if signal.strength < required_signal_strength:
            reasons.append("信号强度低于阈值")
        if safe_mode:
            reasons.append("系统处于安全模式")
        if reconciliation_freeze:
            reasons.append("持仓对账存在漂移，禁止开仓")
        if account is None:
            reasons.append("账户快照不可用")
        else:
            self.margin_latch.update(
                account.margin_ratio_pct,
                cutoff=self.config.margin_ratio_open_cutoff_pct,
                resume=self.config.margin_ratio_resume_pct,
            )
            if self.margin_latch.latched:
                reasons.append("保证金率熔断已触发或数据不可用")
            if account.equity <= 0:
                reasons.append("账户权益非正")
            # In explicit margin-ratio-only mode the operator contract is that
            # available margin and the exchange margin latch, rather than an
            # equity/drawdown budget, decide whether a new entry is possible.
            # Keep the drawdown gate for the alternative risk-budget mode.
            if not self.config.margin_ratio_only_sizing and peak_equity is not None and peak_equity > 0:
                drawdown = 1.0 - account.equity / peak_equity
                if drawdown >= self.config.max_drawdown_pct:
                    reasons.append("累计回撤达到上限")
        if rules is None or not rules.tradable:
            reasons.append("交易规则不可用或交易对不可交易")
        elif rules.max_leverage is not None and self.config.leverage > rules.max_leverage:
            reasons.append("配置杠杆超过交易对上限")
        if price <= 0:
            reasons.append("当前价格不可用")

        open_positions = [item for item in positions if item.is_open]
        reserved_symbols_set = {str(item) for item in reserved_symbols}
        position_count_limit = self.config.max_concurrent_positions
        if (
            position_count_limit > 0
            and len(open_positions) + max(0, int(reserved_position_count)) >= position_count_limit
        ):
            reasons.append("已达到最大同时持仓数")
        if any(item.symbol == signal.symbol for item in open_positions) or signal.symbol in reserved_symbols_set:
            reasons.append("该交易对已有持仓")

        stop_distance, target_distance, exit_model, volatility_pct = _adaptive_exit_distances(
            self.config,
            market_indicators,
            atr_stop_multiplier=atr_stop_multiplier,
        )
        if exit_model == "atr_unavailable":
            reasons.append("ATR波动率不可用，拒绝使用固定止损/止盈")
        if price > 0 and direction == "LONG":
            stop_price = price * (Decimal("1") - Decimal(str(stop_distance)))
            take_profit = price * (Decimal("1") + Decimal(str(target_distance)))
        elif price > 0 and direction == "SHORT":
            stop_price = price * (Decimal("1") + Decimal(str(stop_distance)))
            take_profit = price * (Decimal("1") - Decimal(str(target_distance)))
        else:
            stop_price = Decimal("0")
            take_profit = Decimal("0")

        quantity = Decimal("0")
        notional = Decimal("0")
        max_loss = Decimal("0")
        sizing_model = "margin_ratio_only" if self.config.margin_ratio_only_sizing else "risk_budget"
        if account is not None and account.equity > 0 and price > 0 and rules is not None:
            equity = Decimal(str(account.equity))
            base_max_loss = equity * Decimal(str(self.config.max_loss_per_trade_pct))
            max_loss = base_max_loss * Decimal(str(allocation_scale))
            actual_stop_distance = abs(stop_price - price) / price if stop_price > 0 else Decimal("0")
            # The margin-only mode changes how much capital may be deployed,
            # but it must not waive the configured per-trade loss ceiling.
            # Use the unscaled ceiling for that hard compatibility check so a
            # conservative learning allocation can still take a valid
            # minimum-notional trade; the allocation scale remains enforced by
            # the available-notional budget below.
            loss_budget = base_max_loss if self.config.margin_ratio_only_sizing else max_loss
            by_loss = loss_budget / actual_stop_distance if actual_stop_distance > 0 else Decimal("0")
            cycle_loss_budget = equity * Decimal(str(self.config.max_loss_per_trade_pct)) * Decimal(
                str(max(1, self.config.signal_count_reference))
            )
            by_cycle_loss = (
                max(Decimal("0"), cycle_loss_budget - reserved_loss_value) / actual_stop_distance
                if actual_stop_distance > 0
                else Decimal("0")
            )
            by_equity = equity * Decimal(str(self.config.max_notional_pct)) * Decimal(str(allocation_scale))
            # Keep the uncapped exchange-margin capacity so a single minimum
            # order can still be attempted while the account is below the
            # hard margin latch.  The tapered cycle budget limits follow-up
            # orders; it must not turn a 16--17% margin account into an
            # artificial "cannot open" state when the exchange can still
            # accept the configured minimum notional.
            raw_available_notional = (
                Decimal(str(max(account.available_balance, 0.0)))
                * Decimal(str(self.config.leverage))
            )
            available_notional = raw_available_notional
            if self.config.margin_ratio_only_sizing:
                cycle_use_pct = Decimal(str(self.config.margin_only_cycle_use_pct))
                # Spend more of the available margin when comfortably below
                # the cutoff, and taper the cycle budget linearly as the
                # cutoff nears.  The margin latch remains the hard 18% gate;
                # applying another fixed 0.5 factor here made a 14% account
                # budget so small that the exchange minimum (30 USDT) allowed
                # only one order despite enough available margin for several.
                # This is a budget heuristic, not a guarantee of a particular
                # exchange margin ratio; the next private snapshot remains
                # authoritative and the latch stops further entries at 18%.
                if account.margin_ratio_pct is not None:
                    headroom = max(
                        0.0,
                        (self.config.margin_ratio_open_cutoff_pct - account.margin_ratio_pct)
                        / self.config.margin_ratio_open_cutoff_pct,
                    )
                    cycle_use_pct = min(cycle_use_pct, Decimal(str(headroom)))
                available_notional *= cycle_use_pct
            # ``allocation_scale`` is the per-opportunity share of the
            # cycle budget.  Apply it before the hard remaining-budget cap;
            # subtracting the already reserved amount first would make the
            # second and later candidates receive zero whenever the scale is
            # below 1.0, defeating signal-count diversification.
            scaled_available = available_notional * Decimal(str(allocation_scale))
            remaining_available = max(
                Decimal("0"),
                available_notional - reserved_notional_value,
            )
            by_available = min(scaled_available, remaining_available)
            minimum_notional = max(
                Decimal(str(self.config.min_entry_notional)),
                Decimal(str(rules.min_notional)),
            )
            # Quantity steps are rounded down by the exchange-rule helper.
            # Reserve one additional step (and the symbol minimum quantity)
            # so a target at exactly 30 USDT does not become 29.99 USDT after
            # rounding on low-priced contracts such as 1000BONK.
            minimum_budget = max(
                minimum_notional,
                rules.min_quantity * price,
            ) + rules.quantity_step * price
            if (
                self.config.margin_ratio_only_sizing
                and by_available < minimum_budget
                and (
                    remaining_available >= minimum_budget
                    or (
                        reserved_notional_value <= 0
                        and max(
                            Decimal("0"),
                            raw_available_notional - reserved_notional_value,
                        )
                        >= minimum_budget
                    )
                )
            ):
                # A crowded signal set may produce a proportional share below
                # Binance's minimum order.  Use the minimum for the strongest
                # candidates while the uncapped exchange-margin capacity can
                # still fund it.  The tapered cycle budget still prevents a
                # second minimum order in the same cycle after this fallback.
                by_available = minimum_budget
            if self.config.margin_ratio_only_sizing:
                # In the explicit margin-ratio sizing mode the account's
                # available margin times leverage is the capital budget. The
                # configured per-order ceiling, same-cycle reservation and
                # exchange-side protections remain hard limits; equity-based
                # drawdown/loss budgets are deliberately not entry gates in
                # this mode. Daily realized PnL is observed for reporting and
                # learning, never as a new-entry circuit breaker.
                notional = min(
                    by_available,
                    Decimal(str(self.config.max_entry_notional)),
                )
            else:
                notional = min(
                    by_loss,
                    by_cycle_loss,
                    by_equity,
                    by_available,
                    Decimal(str(self.config.max_entry_notional)),
                )
            quantity = rules.normalize_quantity(notional / price)
            notional = quantity * price
            if self.config.margin_ratio_only_sizing and actual_stop_distance > 0:
                # Report the actual stop-loss exposure even though the
                # equity-based loss budget is not used to reject this order.
                max_loss = notional * actual_stop_distance
            if notional < minimum_notional:
                reasons.append(
                    f"动态风险预算不足以达到最低单笔名义价值 {decimal_string(minimum_notional)}"
                )
                # Never let an entry executor receive a non-zero quantity
                # after this hard minimum has failed.
                quantity = Decimal("0")
                notional = Decimal("0")
            elif not rules.validate_notional(quantity, price):
                reasons.append("按步长取整后未达到最小名义价值")
        else:
            reasons.append("无法计算安全仓位")

        return RiskDecision(
            allowed=not reasons,
            reasons=tuple(reasons),
            direction=direction,
            quantity=quantity,
            notional=notional,
            entry_price=price,
            stop_price=stop_price,
            take_profit_price=take_profit,
            max_loss_amount=max_loss,
            stop_loss_pct=stop_distance,
            take_profit_pct=target_distance,
            exit_model=exit_model,
            volatility_pct=volatility_pct,
            min_entry_notional=self.config.min_entry_notional,
            max_entry_notional=self.config.max_entry_notional,
            allocation_scale=allocation_scale,
            sizing_model=sizing_model,
        )
