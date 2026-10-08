"""Normalized private account, position and reconciliation models."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping


def _number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class AccountSnapshot:
    collected_at: str
    total_wallet_balance: float
    total_margin_balance: float
    available_balance: float
    total_unrealized_profit: float
    total_maint_margin: float
    total_initial_margin: float
    margin_ratio_pct: float | None
    daily_realized_pnl: float
    daily_funding_fee: float
    daily_commission: float
    # Per-symbol cash-flow summaries are kept in the audit record so learning
    # can attribute an exit to the symbol that actually generated the income.
    # They intentionally default to empty mappings for backwards-compatible
    # construction in tests and older callers.
    daily_realized_pnl_by_symbol: dict[str, float] = field(default_factory=dict)
    daily_funding_fee_by_symbol: dict[str, float] = field(default_factory=dict)
    daily_commission_by_symbol: dict[str, float] = field(default_factory=dict)
    daily_commission_rebate: float = 0.0
    daily_commission_rebate_by_symbol: dict[str, float] = field(default_factory=dict)
    daily_net_pnl_by_symbol: dict[str, float] = field(default_factory=dict)

    @property
    def equity(self) -> float:
        return self.total_margin_balance or self.total_wallet_balance

    def to_dict(self) -> dict[str, Any]:
        return {
            "collectedAt": self.collected_at,
            "totalWalletBalance": self.total_wallet_balance,
            "totalMarginBalance": self.total_margin_balance,
            "availableBalance": self.available_balance,
            "totalUnrealizedProfit": self.total_unrealized_profit,
            "totalMaintMargin": self.total_maint_margin,
            "totalInitialMargin": self.total_initial_margin,
            "marginRatioPct": self.margin_ratio_pct,
            "dailyRealizedPnl": self.daily_realized_pnl,
            "dailyFundingFee": self.daily_funding_fee,
            "dailyCommission": self.daily_commission,
            "dailyCommissionRebate": self.daily_commission_rebate,
            "dailyRealizedPnlBySymbol": dict(sorted(self.daily_realized_pnl_by_symbol.items())),
            "dailyFundingFeeBySymbol": dict(sorted(self.daily_funding_fee_by_symbol.items())),
            "dailyCommissionBySymbol": dict(sorted(self.daily_commission_by_symbol.items())),
            "dailyCommissionRebateBySymbol": dict(sorted(self.daily_commission_rebate_by_symbol.items())),
            "dailyNetPnlBySymbol": dict(sorted(self.daily_net_pnl_by_symbol.items())),
            "equity": self.equity,
            "marginRatioFormula": "totalMaintMargin / totalMarginBalance * 100",
        }

    @classmethod
    def from_api(
        cls,
        account: Mapping[str, Any],
        balance_rows: Iterable[Mapping[str, Any]] = (),
        income_rows: Iterable[Mapping[str, Any]] = (),
    ) -> "AccountSnapshot":
        balance = next((row for row in balance_rows if row.get("asset") == "USDT"), {})
        wallet = _number(account.get("totalWalletBalance"), _number(balance.get("balance")))
        margin = _number(account.get("totalMarginBalance"), _number(balance.get("crossWalletBalance"), wallet))
        available = _number(account.get("availableBalance"), _number(balance.get("availableBalance")))
        maint = _number(account.get("totalMaintMargin"))
        if maint == 0.0:
            maint = _number(balance.get("maintMargin"))
        ratio = maint / margin * 100.0 if margin > 0 else None
        realized = 0.0
        funding = 0.0
        commission = 0.0
        commission_rebate = 0.0
        realized_by_symbol: dict[str, float] = {}
        funding_by_symbol: dict[str, float] = {}
        commission_by_symbol: dict[str, float] = {}
        commission_rebate_by_symbol: dict[str, float] = {}

        def add(target: dict[str, float], symbol: str, amount: float) -> None:
            target[symbol] = target.get(symbol, 0.0) + amount

        for row in income_rows:
            amount = _number(row.get("income"))
            income_type = str(row.get("incomeType", ""))
            symbol = str(row.get("symbol") or "__ACCOUNT__")
            if income_type == "REALIZED_PNL":
                realized += amount
                add(realized_by_symbol, symbol, amount)
            elif income_type == "FUNDING_FEE":
                funding += amount
                add(funding_by_symbol, symbol, amount)
            elif income_type == "COMMISSION":
                commission += amount
                add(commission_by_symbol, symbol, amount)
            elif income_type == "COMMISSION_REBATE":
                commission_rebate += amount
                add(commission_rebate_by_symbol, symbol, amount)

        net_by_symbol: dict[str, float] = {}
        for symbol in set(realized_by_symbol) | set(funding_by_symbol) | set(commission_by_symbol) | set(commission_rebate_by_symbol):
            net_by_symbol[symbol] = (
                realized_by_symbol.get(symbol, 0.0)
                + funding_by_symbol.get(symbol, 0.0)
                + commission_by_symbol.get(symbol, 0.0)
                + commission_rebate_by_symbol.get(symbol, 0.0)
            )
        return cls(
            collected_at=_iso_now(),
            total_wallet_balance=wallet,
            total_margin_balance=margin,
            available_balance=available,
            total_unrealized_profit=_number(account.get("totalUnrealizedProfit"), _number(balance.get("crossUnPnl"))),
            total_maint_margin=maint,
            total_initial_margin=_number(account.get("totalInitialMargin")),
            margin_ratio_pct=ratio,
            daily_realized_pnl=realized,
            daily_funding_fee=funding,
            daily_commission=commission,
            daily_realized_pnl_by_symbol=realized_by_symbol,
            daily_funding_fee_by_symbol=funding_by_symbol,
            daily_commission_by_symbol=commission_by_symbol,
            daily_commission_rebate=commission_rebate,
            daily_commission_rebate_by_symbol=commission_rebate_by_symbol,
            daily_net_pnl_by_symbol=net_by_symbol,
        )


@dataclass(frozen=True)
class PositionSnapshot:
    symbol: str
    position_amt: float
    entry_price: float
    mark_price: float
    unrealized_profit: float
    liquidation_price: float | None
    leverage: int | None
    margin_type: str
    isolated: bool
    position_side: str
    notional: float
    update_time_ms: int | None

    @property
    def is_open(self) -> bool:
        return abs(self.position_amt) > 0.0 or abs(self.notional) > 0.0

    @property
    def direction(self) -> str:
        if self.position_side == "LONG" or self.position_amt > 0:
            return "LONG"
        if self.position_side == "SHORT" or self.position_amt < 0:
            return "SHORT"
        return "FLAT"

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "positionAmt": self.position_amt,
            "entryPrice": self.entry_price,
            "markPrice": self.mark_price,
            "unrealizedProfit": self.unrealized_profit,
            "liquidationPrice": self.liquidation_price,
            "leverage": self.leverage,
            "marginType": self.margin_type,
            "isolated": self.isolated,
            "positionSide": self.position_side,
            "notional": self.notional,
            "direction": self.direction,
            "updateTimeMs": self.update_time_ms,
        }

    @classmethod
    def from_api(cls, row: Mapping[str, Any]) -> "PositionSnapshot":
        liq = _number(row.get("liquidationPrice"), 0.0)
        return cls(
            symbol=str(row.get("symbol", "")),
            position_amt=_number(row.get("positionAmt")),
            entry_price=_number(row.get("entryPrice")),
            mark_price=_number(row.get("markPrice")),
            unrealized_profit=_number(row.get("unRealizedProfit"), _number(row.get("unrealizedProfit"))),
            liquidation_price=liq if liq else None,
            leverage=int(_number(row.get("leverage"))) if row.get("leverage") is not None else None,
            margin_type=str(row.get("marginType", "")),
            isolated=str(row.get("isolated", "false")).lower() == "true",
            position_side=str(row.get("positionSide", "BOTH")),
            notional=_number(row.get("notional")),
            update_time_ms=int(row["updateTime"]) if row.get("updateTime") is not None else None,
        )


@dataclass(frozen=True)
class ReconciliationResult:
    exchange_positions: tuple[PositionSnapshot, ...]
    drift: tuple[dict[str, Any], ...]
    freeze_new_entries: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "exchangePositions": [item.to_dict() for item in self.exchange_positions],
            "drift": list(self.drift),
            "freezeNewEntries": self.freeze_new_entries,
        }


def normalize_positions(rows: Iterable[Mapping[str, Any]]) -> tuple[PositionSnapshot, ...]:
    result: list[PositionSnapshot] = []
    for row in rows:
        position = PositionSnapshot.from_api(row)
        if position.is_open:
            result.append(position)
    return tuple(result)


def reconcile_positions(
    local_state: Mapping[str, Any],
    exchange_rows: Iterable[Mapping[str, Any]],
    *,
    managed_symbols: Iterable[str],
) -> ReconciliationResult:
    exchange = normalize_positions(exchange_rows)
    # Use the same serialized key shape as local ``positions`` and
    # ``pendingEntries`` (``SYMBOL:POSITION_SIDE``).  Mixing tuple keys here
    # with string keys below makes every managed position look like a local
    # intent without an exchange position, even when the snapshots match.
    exchange_keys = {f"{item.symbol}:{item.position_side}" for item in exchange}
    local = local_state.get("positions", {})
    if not isinstance(local, Mapping):
        local = {}
    pending = local_state.get("pendingEntries", {})
    if not isinstance(pending, Mapping):
        pending = {}
    managed = set(managed_symbols)
    drift: list[dict[str, Any]] = []
    for position in exchange:
        if position.symbol not in managed:
            drift.append({"type": "unmanaged_exchange_position", "position": position.to_dict()})
            continue
        key = f"{position.symbol}:{position.position_side}"
        local_item = local.get(key)
        if not isinstance(local_item, Mapping) or not local_item.get("managedByBot"):
            pending_item = pending.get(key)
            drift.append(
                {
                    "type": "pending_unprotected_exchange_position" if isinstance(pending_item, Mapping) else "exchange_position_without_local_intent",
                    "key": key,
                    "position": position.to_dict(),
                }
            )
            continue
        local_qty = _number(local_item.get("quantity"))
        if abs(local_qty - abs(position.position_amt)) > max(1e-12, abs(position.position_amt) * 0.0001):
            drift.append(
                {
                    "type": "quantity_drift",
                    "key": key,
                    "localQuantity": local_qty,
                    "exchangeQuantity": abs(position.position_amt),
                }
            )
    for key, local_item in local.items():
        if isinstance(local_item, Mapping) and local_item.get("managedByBot") and key not in exchange_keys:
            drift.append({"type": "local_intent_without_exchange_position", "key": key})
    for key, pending_item in pending.items():
        if isinstance(pending_item, Mapping) and key not in exchange_keys:
            drift.append({"type": "pending_entry_unresolved", "key": key})
    return ReconciliationResult(exchange, tuple(drift), bool(drift))
