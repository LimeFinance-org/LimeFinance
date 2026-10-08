"""Exchange symbol filters and deterministic decimal rounding."""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from typing import Any, Mapping


def _decimal(value: Any, default: str = "0") -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(default)


def decimal_string(value: Decimal | float | int) -> str:
    text = format(Decimal(str(value)).normalize(), "f")
    return text if "." not in text else text.rstrip("0").rstrip(".")


def floor_to_step(value: Decimal | float | int, step: Decimal | float | int) -> Decimal:
    value_decimal = _decimal(value)
    step_decimal = _decimal(step)
    if step_decimal <= 0:
        return value_decimal
    units = (value_decimal / step_decimal).to_integral_value(rounding=ROUND_DOWN)
    return units * step_decimal


@dataclass(frozen=True)
class SymbolRules:
    symbol: str
    status: str
    base_asset: str
    quote_asset: str
    price_tick: Decimal
    quantity_step: Decimal
    min_quantity: Decimal
    max_quantity: Decimal
    min_notional: Decimal
    max_leverage: int | None

    @property
    def tradable(self) -> bool:
        return self.status == "TRADING" and self.quantity_step > 0 and self.price_tick > 0

    def normalize_quantity(self, quantity: Decimal | float | int) -> Decimal:
        result = floor_to_step(quantity, self.quantity_step)
        if result < self.min_quantity:
            return Decimal("0")
        return min(result, self.max_quantity)

    def normalize_price(self, price: Decimal | float | int) -> Decimal:
        return floor_to_step(price, self.price_tick)

    def validate_notional(self, quantity: Decimal, price: Decimal) -> bool:
        return quantity > 0 and quantity * price >= self.min_notional

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "status": self.status,
            "baseAsset": self.base_asset,
            "quoteAsset": self.quote_asset,
            "priceTick": decimal_string(self.price_tick),
            "quantityStep": decimal_string(self.quantity_step),
            "minQuantity": decimal_string(self.min_quantity),
            "maxQuantity": decimal_string(self.max_quantity),
            "minNotional": decimal_string(self.min_notional),
            "maxLeverage": self.max_leverage,
        }

    def with_max_leverage(self, value: int | None) -> "SymbolRules":
        return replace(self, max_leverage=value)

    @classmethod
    def from_exchange_info(cls, row: Mapping[str, Any]) -> "SymbolRules":
        filters = {str(item.get("filterType")): item for item in row.get("filters", []) if isinstance(item, Mapping)}
        quantity = filters.get("MARKET_LOT_SIZE") or filters.get("LOT_SIZE") or {}
        price = filters.get("PRICE_FILTER") or {}
        notional = filters.get("MIN_NOTIONAL") or filters.get("NOTIONAL") or {}
        bracket = row.get("brackets") or row.get("leverageBrackets") or []
        max_leverage: int | None = None
        if isinstance(bracket, list) and bracket and isinstance(bracket[0], Mapping):
            try:
                max_leverage = int(bracket[0].get("initialLeverage"))
            except (TypeError, ValueError):
                max_leverage = None
        return cls(
            symbol=str(row.get("symbol", "")),
            status=str(row.get("status", "")),
            base_asset=str(row.get("baseAsset", "")),
            quote_asset=str(row.get("quoteAsset", "")),
            price_tick=_decimal(price.get("tickSize"), "0.00000001"),
            quantity_step=_decimal(quantity.get("stepSize"), "0.00000001"),
            min_quantity=_decimal(quantity.get("minQty"), "0"),
            max_quantity=_decimal(quantity.get("maxQty"), "999999999"),
            min_notional=_decimal(notional.get("notional"), _decimal(notional.get("minNotional"), "0")),
            max_leverage=max_leverage,
        )


def parse_exchange_rules(exchange_info: Mapping[str, Any], symbols: list[str] | tuple[str, ...]) -> dict[str, SymbolRules]:
    wanted = set(symbols)
    result: dict[str, SymbolRules] = {}
    for row in exchange_info.get("symbols", []):
        if isinstance(row, Mapping) and row.get("symbol") in wanted:
            rule = SymbolRules.from_exchange_info(row)
            result[rule.symbol] = rule
    return result
