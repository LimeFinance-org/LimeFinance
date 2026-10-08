"""Idempotent order intents with exchange-side protection.

The executor is deliberately inert in dry-run mode.  A live mutation requires
both configuration permission and an out-of-band environment confirmation, so
putting ``dryRun: false`` in a file alone cannot start trading.
"""

from __future__ import annotations

import os
import re
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from .auth_client import BinanceAPIError, BinanceSignedClient, UnknownExecutionError
from .exchange_rules import SymbolRules, decimal_string
from .risk import RiskDecision


class LiveTradingNotArmed(RuntimeError):
    """The explicit live-trading activation gate is not satisfied."""


class ProtectionError(RuntimeError):
    """An accepted entry does not have a confirmed exchange-side stop."""


CLIENT_ID_RE = re.compile(r"[^A-Za-z0-9_-]")


def client_order_id(prefix: str, symbol: str, cycle_id: str, suffix: str) -> str:
    raw = f"lime_{prefix}_{symbol}_{cycle_id[:10]}_{suffix}"
    return CLIENT_ID_RE.sub("_", raw)[:36]


@dataclass(frozen=True)
class ExecutionPolicy:
    dry_run: bool
    allow_live_trading: bool
    environment: str
    confirmation_env: str = "LIME_BINANCE_LIVE_CONFIRM"

    @property
    def live_armed(self) -> bool:
        return (
            not self.dry_run
            and self.allow_live_trading
            and os.environ.get(self.confirmation_env) == "I_UNDERSTAND_LIVE_TRADING"
        )

    def assert_live(self) -> None:
        if not self.live_armed:
            raise LiveTradingNotArmed(
                f"实盘未启用：需要 dryRun=false、allowLiveTrading=true，并设置 {self.confirmation_env}=I_UNDERSTAND_LIVE_TRADING"
            )


@dataclass(frozen=True)
class OrderIntent:
    symbol: str
    direction: str
    quantity: Decimal
    entry_price: Decimal
    stop_price: Decimal
    take_profit_price: Decimal
    cycle_id: str
    position_side: str = "BOTH"

    @property
    def entry_side(self) -> str:
        return "BUY" if self.direction == "LONG" else "SELL"

    @property
    def exit_side(self) -> str:
        return "SELL" if self.direction == "LONG" else "BUY"

    def entry_client_id(self) -> str:
        return client_order_id("entry", self.symbol, self.cycle_id, "m")

    def stop_client_id(self) -> str:
        return client_order_id("protect", self.symbol, self.cycle_id, "s")

    def take_profit_client_id(self) -> str:
        return client_order_id("takeprofit", self.symbol, self.cycle_id, "t")

    def trailing_client_id(self) -> str:
        return client_order_id("trailing", self.symbol, self.cycle_id, "r")

    def to_plan(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "direction": self.direction,
            "quantity": decimal_string(self.quantity),
            "entryPriceReference": decimal_string(self.entry_price),
            "stopPrice": decimal_string(self.stop_price),
            "takeProfitPrice": decimal_string(self.take_profit_price),
            "positionSide": self.position_side,
            "entryClientOrderId": self.entry_client_id(),
            "stopClientOrderId": self.stop_client_id(),
            "takeProfitClientOrderId": self.take_profit_client_id(),
            "trailingClientOrderId": self.trailing_client_id(),
        }


class OrderExecutor:
    _PROTECTION_TERMINAL = frozenset(
        {
            "CANCELED",
            "CANCELLED",
            "EXPIRED",
            "REJECTED",
            "FINISHED",
            "TRIGGERED",
            "EXPIRED_IN_MATCH",
            "PENDING_CANCEL",
        }
    )

    def __init__(
        self,
        client: BinanceSignedClient | None,
        policy: ExecutionPolicy,
        *,
        enable_take_profit: bool = True,
        enable_trailing_stop: bool = False,
        trailing_callback_rate_pct: float = 1.0,
    ) -> None:
        self.client = client
        self.policy = policy
        self.enable_take_profit = enable_take_profit
        self.enable_trailing_stop = enable_trailing_stop
        self.trailing_callback_rate_pct = trailing_callback_rate_pct

    def _entry_params(self, intent: OrderIntent, rules: SymbolRules | None) -> dict[str, Any]:
        quantity = rules.normalize_quantity(intent.quantity) if rules else intent.quantity
        if quantity <= 0:
            raise ValueError("入场数量按交易所步长取整后为 0")
        params: dict[str, Any] = {
            "symbol": intent.symbol,
            "side": intent.entry_side,
            "type": "MARKET",
            "quantity": decimal_string(quantity),
            "newClientOrderId": intent.entry_client_id(),
            "newOrderRespType": "RESULT",
        }
        if intent.position_side != "BOTH":
            params["positionSide"] = intent.position_side
        return params

    def _stop_params(self, intent: OrderIntent, rules: SymbolRules | None) -> dict[str, Any]:
        stop = rules.normalize_price(intent.stop_price) if rules else intent.stop_price
        params: dict[str, Any] = {
            "symbol": intent.symbol,
            "side": intent.exit_side,
            "algoType": "CONDITIONAL",
            "type": "STOP_MARKET",
            "triggerPrice": decimal_string(stop),
            "closePosition": "true",
            "workingType": "MARK_PRICE",
            "priceProtect": "true",
            "clientAlgoId": intent.stop_client_id(),
        }
        if intent.position_side != "BOTH":
            params["positionSide"] = intent.position_side
        return params

    def _take_profit_params(self, intent: OrderIntent, rules: SymbolRules | None) -> dict[str, Any]:
        target = rules.normalize_price(intent.take_profit_price) if rules else intent.take_profit_price
        params: dict[str, Any] = {
            "symbol": intent.symbol,
            "side": intent.exit_side,
            "algoType": "CONDITIONAL",
            "type": "TAKE_PROFIT_MARKET",
            "triggerPrice": decimal_string(target),
            "closePosition": "true",
            "workingType": "MARK_PRICE",
            "priceProtect": "true",
            "clientAlgoId": intent.take_profit_client_id(),
        }
        if intent.position_side != "BOTH":
            params["positionSide"] = intent.position_side
        return params

    @classmethod
    def _protection_status(cls, result: Any) -> str:
        if not isinstance(result, dict):
            return ""
        status = result.get("algoStatus")
        if status is None:
            status = result.get("status")
        if status is None and (result.get("algoId") is not None or result.get("clientAlgoId")):
            # Some Algo API ACK responses contain only identifiers.  The
            # identifiers are enough to query the order during reconciliation.
            return "NEW"
        return str(status or "").upper()

    @classmethod
    def _protection_is_active(cls, result: Any) -> bool:
        status = cls._protection_status(result)
        return bool(status) and status not in cls._PROTECTION_TERMINAL

    def _place_protection(self, params: dict[str, Any]) -> dict[str, Any]:
        """Place a STOP/TAKE_PROFIT through Binance's Algo Order API."""

        if self.client is None:
            raise RuntimeError("实盘执行器没有私有客户端")
        method = getattr(self.client, "place_algo_order", None)
        if not callable(method):
            raise ProtectionError("私有客户端不支持 Binance Algo Order API，拒绝挂保护单")
        try:
            result = method(params)
        except BinanceAPIError as exc:
            if exc.code != -4130:
                raise
            # The order may have been accepted by a prior attempt or may have
            # survived a position handoff while the local snapshot was stale.
            # Reuse an active same-direction protection instead of turning an
            # idempotent duplicate into a safe-mode cycle.
            get_open_algo = getattr(self.client, "get_open_algo_orders", None)
            if not callable(get_open_algo):
                raise
            try:
                existing_orders = get_open_algo(params.get("symbol"))
            except TypeError:
                existing_orders = get_open_algo()
            except Exception:
                raise
            if not isinstance(existing_orders, list):
                raise

            def truthy(value: Any) -> bool:
                return str(value).lower() in {"1", "true", "yes"}

            expected_side = str(params.get("side") or "").upper()
            expected_position_side = str(params.get("positionSide") or "BOTH")
            expected_type = str(params.get("type") or "").upper()
            for item in existing_orders:
                if not isinstance(item, dict):
                    continue
                item_type = str(item.get("orderType") or item.get("type") or "").upper()
                if (
                    str(item.get("symbol") or "") == str(params.get("symbol") or "")
                    and str(item.get("side") or "").upper() == expected_side
                    and str(item.get("positionSide") or "BOTH") == expected_position_side
                    and item_type == expected_type
                    and truthy(item.get("closePosition"))
                    and str(item.get("algoStatus") or item.get("status") or "NEW").upper()
                    not in self._PROTECTION_TERMINAL
                ):
                    return item
            raise
        if not isinstance(result, dict):
            raise ProtectionError("Algo 保护单响应结构无效")
        return result

    def _query_protection(self, symbol: str, client_algo_id: str) -> dict[str, Any]:
        if self.client is None:
            raise RuntimeError("实盘执行器没有私有客户端")
        method = getattr(self.client, "get_algo_order", None)
        if not callable(method):
            raise ProtectionError("私有客户端不支持查询 Binance Algo 保护单")
        result = method(symbol, client_algo_id=client_algo_id)
        if not isinstance(result, dict):
            raise ProtectionError("Algo 保护单查询响应结构无效")
        return result

    def _trailing_params(self, intent: OrderIntent, rules: SymbolRules | None) -> dict[str, Any]:
        quantity = rules.normalize_quantity(intent.quantity) if rules else intent.quantity
        params: dict[str, Any] = {
            "symbol": intent.symbol,
            "side": intent.exit_side,
            "algoType": "CONDITIONAL",
            "type": "TRAILING_STOP_MARKET",
            "quantity": decimal_string(quantity),
            "callbackRate": decimal_string(self.trailing_callback_rate_pct),
            "workingType": "MARK_PRICE",
            "clientAlgoId": intent.trailing_client_id(),
        }
        if intent.position_side != "BOTH":
            params["positionSide"] = intent.position_side
        else:
            params["reduceOnly"] = "true"
        return params

    def _recover_market_entry(self, intent: OrderIntent) -> dict[str, Any]:
        """Resolve a timed-out MARKET order after brief exchange propagation lag.

        Binance can accept a MARKET order and briefly return ``-2013`` when the
        follow-up lookup races the matching engine.  Bounded retries avoid
        converting that normal propagation window into a full safe-mode cycle;
        if the order is still unknown, the original exception remains visible
        and the next reconciliation remains authoritative.
        """

        if self.client is None:
            raise RuntimeError("实盘执行器没有私有客户端")
        last_error: BinanceAPIError | None = None
        for attempt in range(3):
            try:
                return self.client.get_order(intent.symbol, client_order_id=intent.entry_client_id())
            except BinanceAPIError as exc:
                last_error = exc
                if exc.code != -2013 or attempt >= 2:
                    raise
                time.sleep(0.5 * (2**attempt))
        if last_error is not None:
            raise last_error
        raise RuntimeError("无法查询入场订单")

    def submit_protected_entry(self, intent: OrderIntent, *, rules: SymbolRules | None = None) -> dict[str, Any]:
        plan = intent.to_plan()
        plan["entryParams"] = self._entry_params(intent, rules)
        plan["stopParams"] = self._stop_params(intent, rules)
        if self.enable_take_profit:
            plan["takeProfitParams"] = self._take_profit_params(intent, rules)
        if self.enable_trailing_stop:
            plan["trailingParams"] = self._trailing_params(intent, rules)
        if self.policy.dry_run:
            return {"status": "dry_run", "submitted": False, "protected": False, "plan": plan}
        self.policy.assert_live()
        if self.client is None:
            raise RuntimeError("实盘执行器没有私有客户端")

        try:
            entry = self.client.place_order(plan["entryParams"])
        except UnknownExecutionError:
            entry = self._recover_market_entry(intent)
        except BinanceAPIError as exc:
            # A few Binance gateways have returned a plain ``-2013`` for a
            # MARKET mutation while the order is still propagating.  Treat
            # only this exact code as an ambiguous execution result and do a
            # bounded, read-only lookup.  Never submit the MARKET order a
            # second time: if the lookup cannot resolve it, reconciliation
            # remains authoritative on the next cycle.
            if exc.code != -2013:
                raise
            entry = self._recover_market_entry(intent)
        entry_status = str(entry.get("status", ""))
        try:
            executed_qty = Decimal(str(entry.get("executedQty", "0")))
        except (ArithmeticError, ValueError):
            executed_qty = Decimal("0")
        if entry_status in {"CANCELED", "EXPIRED", "REJECTED", "EXPIRED_IN_MATCH"}:
            return {"status": entry_status or "REJECTED", "submitted": True, "protected": False, "entry": entry}
        # A MARKET order normally returns FILLED.  If the exchange reports a
        # pending/empty result, do not place a closePosition stop against a
        # position that may not exist yet.  The caller records this as a
        # critical unprotected submission and the next reconciliation decides
        # what actually exists; blindly retrying could duplicate the entry.
        if executed_qty <= 0:
            return {
                "status": entry_status or "UNKNOWN",
                "submitted": True,
                "protected": False,
                "entry": entry,
                "protectionError": "入场尚未确认成交，未挂保护单",
            }

        # Once the entry is confirmed filled, a stop failure is a known
        # unprotected-entry state.  Return structured evidence instead of
        # raising away the entry response: the autonomous runner can persist
        # the pending intent, freeze new entries, and repair the stop on the
        # next authoritative reconciliation cycle.
        try:
            stop = self._place_protection(plan["stopParams"])
        except UnknownExecutionError:
            try:
                stop = self._query_protection(intent.symbol, intent.stop_client_id())
            except Exception as exc:
                return {
                    "status": "unprotected",
                    "submitted": True,
                    "protected": False,
                    "entry": entry,
                    "protectionError": f"STOP_MARKET 执行结果未知且查询失败: {exc.__class__.__name__}",
                }
        except Exception as exc:
            return {
                "status": "unprotected",
                "submitted": True,
                "protected": False,
                "entry": entry,
                "protectionError": f"STOP_MARKET 未确认: {exc.__class__.__name__}",
            }
        stop_status = self._protection_status(stop)
        if not self._protection_is_active(stop):
            return {
                "status": "unprotected",
                "submitted": True,
                "protected": False,
                "entry": entry,
                "protection": {"stop": stop},
                "protectionError": "入场已成交，但交易所侧 STOP_MARKET 未保持有效",
            }
        protection_orders: dict[str, Any] = {"stop": stop}
        protection_errors: list[str] = []
        for key in ("takeProfitParams", "trailingParams"):
            if key not in plan:
                continue
            try:
                order = self._place_protection(plan[key])
                protection_orders[key.removesuffix("Params")] = order
            except UnknownExecutionError:
                try:
                    order = self._query_protection(intent.symbol, plan[key]["clientAlgoId"])
                    protection_orders[key.removesuffix("Params")] = order
                except Exception as exc:
                    protection_errors.append(f"{key}: {exc.__class__.__name__}: {exc}")
            except Exception as exc:
                protection_errors.append(f"{key}: {exc.__class__.__name__}: {exc}")
        return {
            "status": "protected",
            "submitted": True,
            "protected": True,
            "entry": entry,
            "protection": protection_orders,
            "protectionErrors": protection_errors,
        }

    def ensure_protective_stop(self, intent: OrderIntent, *, rules: SymbolRules | None = None) -> dict[str, Any]:
        params = self._stop_params(intent, rules)
        if self.policy.dry_run:
            return {"status": "dry_run", "submitted": False, "params": params}
        self.policy.assert_live()
        if self.client is None:
            raise RuntimeError("实盘执行器没有私有客户端")
        try:
            result = self._place_protection(params)
        except UnknownExecutionError:
            result = self._query_protection(intent.symbol, params["clientAlgoId"])
        status = self._protection_status(result) or "UNKNOWN"
        if not self._protection_is_active(result):
            raise ProtectionError("补挂 STOP_MARKET 后仍未处于有效状态")
        return {
            "status": status,
            "submitted": True,
            "order": result,
            "clientAlgoId": result.get("clientAlgoId") or params["clientAlgoId"],
            "algoId": result.get("algoId"),
        }

    def ensure_protective_take_profit(
        self,
        intent: OrderIntent,
        *,
        rules: SymbolRules | None = None,
    ) -> dict[str, Any]:
        """Ensure the configured exchange-side TAKE_PROFIT_MARKET exists."""

        params = self._take_profit_params(intent, rules)
        if self.policy.dry_run:
            return {"status": "dry_run", "submitted": False, "params": params}
        self.policy.assert_live()
        if self.client is None:
            raise RuntimeError("实盘执行器没有私有客户端")
        try:
            result = self._place_protection(params)
        except UnknownExecutionError:
            result = self._query_protection(intent.symbol, params["clientAlgoId"])
        status = self._protection_status(result) or "UNKNOWN"
        if not self._protection_is_active(result):
            raise ProtectionError("补挂 TAKE_PROFIT_MARKET 后仍未处于有效状态")
        return {
            "status": status,
            "submitted": True,
            "order": result,
            "clientAlgoId": result.get("clientAlgoId") or params["clientAlgoId"],
            "algoId": result.get("algoId"),
        }

    def ensure_protective_trailing(
        self,
        intent: OrderIntent,
        *,
        rules: SymbolRules | None = None,
    ) -> dict[str, Any]:
        """Ensure a quantity-based exchange-side trailing stop exists."""

        params = self._trailing_params(intent, rules)
        if self.policy.dry_run:
            return {"status": "dry_run", "submitted": False, "params": params}
        self.policy.assert_live()
        if self.client is None:
            raise RuntimeError("实盘执行器没有私有客户端")
        try:
            result = self._place_protection(params)
        except UnknownExecutionError:
            result = self._query_protection(intent.symbol, params["clientAlgoId"])
        status = self._protection_status(result) or "UNKNOWN"
        if not self._protection_is_active(result):
            raise ProtectionError("补挂 TRAILING_STOP_MARKET 后仍未处于有效状态")
        return {
            "status": status,
            "submitted": True,
            "order": result,
            "clientAlgoId": result.get("clientAlgoId") or params["clientAlgoId"],
            "algoId": result.get("algoId"),
        }

    def cancel_orders(
        self,
        symbol: str,
        client_order_ids: tuple[str, ...],
        *,
        algo_client_order_ids: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Cancel only the bot-owned protection ids for an orphaned position.

        This intentionally avoids a symbol-wide cancel in Hedge Mode (and is
        safer in One-way Mode too).  Unknown cancel results are queried once;
        callers keep the local intent if any id remains uncertain.
        """

        ids = tuple(dict.fromkeys(item for item in client_order_ids if item))
        if not ids:
            return {"status": "nothing_to_cancel", "submitted": False, "errors": []}
        if self.policy.dry_run:
            return {"status": "dry_run", "submitted": False, "cancelled": list(ids), "errors": []}
        self.policy.assert_live()
        if self.client is None:
            raise RuntimeError("实盘执行器没有私有客户端")
        cancelled: list[dict[str, Any]] = []
        errors: list[str] = []
        algo_ids = set(algo_client_order_ids)
        for order_id in ids:
            if order_id in algo_ids:
                try:
                    method = getattr(self.client, "cancel_algo_order", None)
                    if not callable(method):
                        raise ProtectionError("私有客户端不支持撤销 Binance Algo 保护单")
                    result = method(symbol, client_algo_id=order_id)
                    cancelled.append(result)
                    continue
                except UnknownExecutionError:
                    try:
                        result = self._query_protection(symbol, order_id)
                        if self._protection_is_active(result):
                            errors.append(f"{order_id}: cancel result unknown ({self._protection_status(result)})")
                        else:
                            cancelled.append(result)
                        continue
                    except Exception as exc:
                        # A protection that triggered between the status
                        # query and cancel request is already terminal.  The
                        # exchange may surface that race from the follow-up
                        # Algo lookup as -2013; treat it as an idempotent
                        # successful cleanup rather than freezing the account.
                        if getattr(exc, "code", None) in {-2011, -2013}:
                            cancelled.append({"clientOrderId": order_id, "status": "CANCELED"})
                        else:
                            errors.append(f"{order_id}: {exc.__class__.__name__}: {exc}")
                        continue
                except Exception as exc:
                    if getattr(exc, "code", None) not in {-2011, -2013}:
                        errors.append(f"{order_id}: {exc.__class__.__name__}: {exc}")
                        continue
                    # If Binance says this is not an Algo order, fall through
                    # to the ordinary order endpoint (useful for legacy
                    # trailing/order ids retained in older local state).
            try:
                result = self.client.cancel_order(symbol, client_order_id=order_id)
                cancelled.append(result)
            except UnknownExecutionError:
                try:
                    result = self.client.get_order(symbol, client_order_id=order_id)
                    status = str(result.get("status", "UNKNOWN"))
                    if status not in {"CANCELED", "EXPIRED", "REJECTED"}:
                        errors.append(f"{order_id}: cancel result unknown ({status})")
                    else:
                        cancelled.append(result)
                except Exception as exc:
                    errors.append(f"{order_id}: {exc.__class__.__name__}: {exc}")
            except Exception as exc:
                # A protection that already triggered/expired is terminal for
                # cleanup purposes; Binance reports it as an unknown order.
                if getattr(exc, "code", None) in {-2011, -2013}:
                    cancelled.append({"clientOrderId": order_id, "status": "CANCELED"})
                else:
                    errors.append(f"{order_id}: {exc.__class__.__name__}: {exc}")
        return {
            "status": "cancelled" if not errors else "partial",
            "submitted": bool(cancelled or errors),
            "cancelled": cancelled,
            "errors": errors,
        }

    def _close_trade_audit(self, symbol: str, order: dict[str, Any]) -> dict[str, Any] | None:
        """Best-effort per-order fill/PnL evidence after a confirmed close.

        ``dailyRealizedPnl`` is cumulative and a MARKET order response does
        not reliably include the final fill breakdown.  Querying user trades
        by the confirmed order id gives the audit log a single-order gross
        realized PnL, commission, quantity and average fill price.  This is
        deliberately read-only and never affects the close result: account
        income remains the authoritative source for learning/funding.
        """

        if self.client is None or not isinstance(order, dict):
            return None
        order_id = order.get("orderId")
        get_trades = getattr(self.client, "get_user_trades", None)
        if order_id is None or not callable(get_trades):
            return None
        try:
            trades = get_trades(symbol, limit=100)
        except Exception as exc:
            return {
                "status": "unavailable",
                "orderId": order_id,
                "error": f"{exc.__class__.__name__}: {exc}",
            }
        if not isinstance(trades, list):
            return {"status": "unavailable", "orderId": order_id, "error": "成交响应结构无效"}
        order_id_text = str(order_id)
        fills = [
            item
            for item in trades
            if isinstance(item, dict) and str(item.get("orderId")) == order_id_text
        ]
        if not fills:
            # User-trade publication can lag the order endpoint by one short
            # interval.  Preserve that fact in the log instead of claiming a
            # zero-PnL close.
            return {
                "status": "pending",
                "orderId": order_id,
                "reason": "成交已确认，但 userTrades 尚未发布该订单",
            }

        def amount(item: dict[str, Any], key: str) -> Decimal:
            try:
                value = Decimal(str(item.get(key, "0")))
            except (ArithmeticError, TypeError, ValueError):
                return Decimal("0")
            return value if value.is_finite() else Decimal("0")

        executed_qty = sum((abs(amount(item, "qty")) for item in fills), Decimal("0"))
        realized_pnl = sum((amount(item, "realizedPnl") for item in fills), Decimal("0"))
        commission_by_asset: dict[str, Decimal] = {}
        weighted_price = Decimal("0")
        for item in fills:
            qty = abs(amount(item, "qty"))
            weighted_price += amount(item, "price") * qty
            asset = str(item.get("commissionAsset") or "UNKNOWN").upper()
            commission_by_asset[asset] = commission_by_asset.get(asset, Decimal("0")) + amount(item, "commission")
        average_price = weighted_price / executed_qty if executed_qty > 0 else Decimal("0")
        result: dict[str, Any] = {
            "status": "filled",
            "orderId": order_id,
            "tradeCount": len(fills),
            "executedQty": decimal_string(executed_qty),
            "averagePrice": decimal_string(average_price),
            "realizedPnl": decimal_string(realized_pnl),
            "commissionByAsset": {
                asset: decimal_string(value)
                for asset, value in sorted(commission_by_asset.items())
            },
            # Funding is not part of userTrades; the account income snapshot
            # supplies it separately and the learner adds it there.
            "pnlBasis": "realizedPnl_plus_commission_excludes_funding",
        }
        stable_fee = sum(
            (value for asset, value in commission_by_asset.items() if asset in {"USDT", "USDC", "BUSD"}),
            Decimal("0"),
        )
        if all(asset in {"USDT", "USDC", "BUSD"} for asset in commission_by_asset):
            result["netTradePnlExcludingFunding"] = decimal_string(realized_pnl - stable_fee)
        return result

    def close_position(
        self,
        position: Any,
        *,
        cycle_id: str,
        protection_client_order_ids: tuple[str, ...] = (),
        protection_algo_client_order_ids: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        symbol = str(position.symbol)
        quantity = abs(Decimal(str(position.position_amt)))
        params: dict[str, Any] = {
            "symbol": symbol,
            "side": "SELL" if getattr(position, "direction", "LONG") == "LONG" else "BUY",
            "type": "MARKET",
            "quantity": decimal_string(quantity),
            "newClientOrderId": client_order_id("exit", symbol, cycle_id, "m"),
            "newOrderRespType": "RESULT",
        }
        position_side = getattr(position, "position_side", "BOTH")
        if position_side != "BOTH":
            # Binance rejects reduceOnly in Hedge Mode; positionSide itself
            # makes this a position-reducing close for that leg.
            params["positionSide"] = position_side
        else:
            params["reduceOnly"] = "true"
        if self.policy.dry_run:
            return {"status": "dry_run", "submitted": False, "params": params}
        self.policy.assert_live()
        if self.client is None:
            raise RuntimeError("实盘执行器没有私有客户端")
        try:
            result = self.client.place_order(params)
        except UnknownExecutionError as unknown:
            try:
                result = self.client.get_order(symbol, client_order_id=params["newClientOrderId"])
            except BinanceAPIError as exc:
                if exc.code not in {-2011, -2013}:
                    raise
                # The order lookup can race with a protection order (or an
                # exchange-side expiration) and return "order does not
                # exist".  Reconcile the position before deciding whether
                # this is already closed; never blindly submit a second
                # reduce-only market order after an unknown result.
                position_open: bool | None = None
                get_positions = getattr(self.client, "get_position_risk", None)
                if callable(get_positions):
                    try:
                        rows = get_positions(symbol)
                        position_open = any(
                            isinstance(row, dict)
                            and str(row.get("symbol") or symbol) == symbol
                            and str(row.get("positionSide") or "BOTH") == str(position_side)
                            and abs(float(row.get("positionAmt") or 0.0)) > 0.0
                            for row in rows
                        )
                    except (TypeError, ValueError, OSError, BinanceAPIError):
                        position_open = None
                return {
                    "status": "ALREADY_CLOSED" if position_open is False else "UNKNOWN_EXECUTION",
                    "submitted": False,
                    "positionOpen": position_open,
                    "rejectedCode": exc.code,
                    "reason": (
                        "平仓订单查询返回不存在，交易所仓位已消失，疑似保护单先成交"
                        if position_open is False
                        else "平仓订单结果未知且查询返回不存在，保留现有交易所保护单并等待下轮对账"
                    ),
                    "unknownExecution": str(unknown),
                }
        except BinanceAPIError as exc:
            if exc.code != -2022:
                raise
            # A STOP/TAKE_PROFIT or another reduce-only close can win the
            # matching-engine race.  Binance then rejects this market close
            # even though the intended risk reduction may already be done.
            # Reconcile the authoritative position before deciding whether to
            # surface an error; never resubmit a potentially duplicate close.
            position_open: bool | None = None
            get_positions = getattr(self.client, "get_position_risk", None)
            if callable(get_positions):
                try:
                    rows = get_positions(symbol)
                    position_open = any(
                        isinstance(row, dict)
                        and str(row.get("symbol") or symbol) == symbol
                        and str(row.get("positionSide") or "BOTH") == str(position_side)
                        and abs(float(row.get("positionAmt") or 0.0)) > 0.0
                        for row in rows
                    )
                except (TypeError, ValueError, OSError, BinanceAPIError):
                    position_open = None
            return {
                "status": "ALREADY_CLOSED" if position_open is False else "REJECTED_REDUCE_ONLY",
                "submitted": False,
                "positionOpen": position_open,
                "rejectedCode": exc.code,
                "reason": (
                    "交易所仓位已消失，疑似保护单先成交"
                    if position_open is False
                    else "减仓竞态未确认，保留现有交易所保护单并等待下轮对账"
                ),
            }
        status = str(result.get("status", "UNKNOWN"))
        cancel_error = None
        if status == "FILLED":
            errors: list[str] = []
            if protection_client_order_ids:
                cleanup = self.cancel_orders(
                    symbol,
                    protection_client_order_ids,
                    algo_client_order_ids=protection_algo_client_order_ids,
                )
                errors.extend(str(item) for item in cleanup.get("errors", ()))
            elif position_side == "BOTH":
                try:
                    self.client.cancel_all_open_orders(symbol)
                except Exception as exc:
                    errors.append(f"all: {exc.__class__.__name__}: {exc}")
            else:
                # A symbol-wide cancel in Hedge Mode could remove the other
                # leg's stop.  Keep unknown protection orders until targeted
                # ids are available from reconciliation.
                errors.append("Hedge Mode 未提供保护单 clientOrderId，未执行按 symbol 全撤")
            if errors:
                cancel_error = "; ".join(errors)
        else:
            cancel_error = "平仓未确认完全成交，保留保护单"
        result_payload = {
            "status": status,
            "submitted": True,
            "order": result,
            "cancelProtectionError": cancel_error,
        }
        if status == "FILLED":
            trade_audit = self._close_trade_audit(symbol, result)
            if trade_audit is not None:
                result_payload["tradeAudit"] = trade_audit
        return result_payload
