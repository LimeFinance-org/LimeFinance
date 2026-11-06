"""Cross-margin USDT-M account (one-way mode), following Binance rules.

    margin balance   = wallet balance + Σ unrealized PnL (mark price)
    maintenance      = Σ (|notional| × MMR − cum)          tier by |notional| at mark
    margin ratio     = maintenance / margin balance          >= 1  -> liquidation
    initial margin   = Σ |notional| / leverage
    available        = margin balance − initial margin       (new orders need IM + fees)

Liquidation is simulated as closing every position at mark price and charging
the symbol's liquidationFee on the closed notional; the wallet is floored at 0.
Any liquidation is a hard failure for a strategy (PLAN.md section 0).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from perp.config import LEVERAGE, MAX_TOTAL_NOTIONAL, MIN_ORDER_NOTIONAL
from perp.data.exchange_rules import SymbolRules


@dataclass
class Position:
    symbol: str
    qty: float = 0.0          # signed: >0 long, <0 short
    entry: float = 0.0        # average entry price

    def notional(self, mark: float) -> float:
        return abs(self.qty) * mark

    def upnl(self, mark: float) -> float:
        return self.qty * (mark - self.entry)


@dataclass
class Fill:
    time: int
    symbol: str
    qty: float          # signed order quantity
    price: float
    fee: float
    realized: float     # realized PnL before fee
    reason: str


@dataclass
class Account:
    rules: dict[str, SymbolRules]
    wallet: float
    leverage: int = LEVERAGE
    max_total_notional: float = MAX_TOTAL_NOTIONAL
    positions: dict[str, Position] = field(default_factory=dict)
    fills: list[Fill] = field(default_factory=list)
    funding_paid: float = 0.0
    fees_paid: float = 0.0
    withdrawn: float = 0.0
    liquidated: bool = False

    # ---- valuation -------------------------------------------------------
    def upnl(self, marks: dict[str, float]) -> float:
        return sum(p.upnl(marks[s]) for s, p in self.positions.items())

    def margin_balance(self, marks: dict[str, float]) -> float:
        return self.wallet + self.upnl(marks)

    def total_notional(self, marks: dict[str, float]) -> float:
        return sum(p.notional(marks[s]) for s, p in self.positions.items())

    def maint_margin(self, marks: dict[str, float]) -> float:
        return sum(self.rules[s].maint_margin(p.notional(marks[s])) for s, p in self.positions.items())

    def initial_margin(self, marks: dict[str, float]) -> float:
        return self.total_notional(marks) / self.leverage

    def margin_ratio(self, marks: dict[str, float]) -> float:
        mb = self.margin_balance(marks)
        mm = self.maint_margin(marks)
        if mm <= 0:
            return 0.0
        return float("inf") if mb <= 0 else mm / mb

    def available(self, marks: dict[str, float]) -> float:
        return self.margin_balance(marks) - self.initial_margin(marks)

    # ---- order checks ----------------------------------------------------
    def can_open(self, symbol: str, add_notional: float, marks: dict[str, float], fee_rate: float) -> str | None:
        """Return None if an *increasing* order of add_notional is allowed, else the reason."""
        r = self.rules[symbol]
        if add_notional < r.order_min_notional(MIN_ORDER_NOTIONAL):
            return "below_min_notional"
        pos = self.positions.get(symbol)
        new_sym_notional = (pos.notional(marks[symbol]) if pos else 0.0) + add_notional
        if r.max_leverage_at(new_sym_notional) < self.leverage:
            return "bracket_leverage"
        if self.total_notional(marks) + add_notional > self.max_total_notional + 1e-9:
            return "total_notional_cap"
        if self.available(marks) < add_notional / self.leverage + add_notional * fee_rate:
            return "insufficient_margin"
        return None

    # ---- state changes ---------------------------------------------------
    def fill(self, time: int, symbol: str, qty: float, price: float, fee_rate: float, reason: str) -> Fill:
        """Apply a fill of signed qty at price. Handles open, add, reduce, close and flip."""
        pos = self.positions.setdefault(symbol, Position(symbol))
        realized = 0.0
        if pos.qty == 0 or (pos.qty > 0) == (qty > 0):           # open / add
            new_qty = pos.qty + qty
            pos.entry = (pos.entry * abs(pos.qty) + price * abs(qty)) / abs(new_qty)
            pos.qty = new_qty
        else:                                                    # reduce / close / flip
            closing = min(abs(qty), abs(pos.qty))
            sign = 1.0 if pos.qty > 0 else -1.0
            realized = closing * (price - pos.entry) * sign
            remaining = abs(qty) - closing
            pos.qty += qty if remaining == 0 else -pos.qty
            if remaining > 0:                                    # flip
                pos.qty = remaining * (1.0 if qty > 0 else -1.0)
                pos.entry = price
            elif abs(pos.qty) < 1e-15:
                pos.qty = 0.0
        fee = abs(qty) * price * fee_rate
        self.wallet += realized - fee
        self.fees_paid += fee
        if pos.qty == 0:
            del self.positions[symbol]
        f = Fill(time, symbol, qty, price, fee, realized, reason)
        self.fills.append(f)
        return f

    def apply_funding(self, symbol: str, rate: float, mark: float) -> float:
        """Longs pay positive rates, shorts receive them. Returns amount paid (negative = received)."""
        pos = self.positions.get(symbol)
        if not pos:
            return 0.0
        paid = pos.qty * mark * rate
        self.wallet -= paid
        self.funding_paid += paid
        return paid

    def check_liquidation(self, time: int, marks: dict[str, float]) -> bool:
        if self.liquidated or not self.positions or self.margin_ratio(marks) < 1.0:
            return False
        for s in list(self.positions):
            p = self.positions[s]
            notional = p.notional(marks[s])
            self.fill(time, s, -p.qty, marks[s], 0.0, "liquidation")
            fee = notional * self.rules[s].liquidation_fee
            self.wallet -= fee
            self.fees_paid += fee
        self.wallet = max(self.wallet, 0.0)
        self.liquidated = True
        return True

    def withdraw(self, amount: float) -> None:
        """Move profit out of the futures wallet (compounding variant B)."""
        amount = max(0.0, min(amount, self.wallet))
        self.wallet -= amount
        self.withdrawn += amount
