"""S2 自动交易执行器：通过 baw CLI 调用币安 Web3 钱包下单。

流程：
1. 买入：市价 swap（1 USDT）→ 轮询订单到 FINISHED → 查币余额 → 挂限价止盈单（成交价 × 1.3）
2. 卖出（平仓）：取消未成交的止盈单 → 市价全卖该币
3. 止盈单状态检查：轮询限价单状态，FINISHED 即止盈成交

默认 dry_run：只打印将执行的 baw 命令，不真实下单。
"""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass
from typing import Any

# 常见交易对地址（币安 Web3 钱包官方文档 Common Token Addresses）
USDT_SOLANA = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
USDT_BSC = "0x55d398326f99059fF775485246999027B3197955"


def _usdt(chain_id: str) -> str:
    return USDT_SOLANA if chain_id == "CT_501" else USDT_BSC


@dataclass(frozen=True)
class TradeConfig:
    """自动交易配置（config.json 的 s2.trade 段）。"""

    enabled: bool = False
    dry_run: bool = True
    buy_quote_usdt: float = 1.0
    take_profit_pct: float = 30.0
    stop_loss_pct: float = 25.0
    smy_multiplier: float = 5.0
    baw_bin: str = "baw.cmd"
    slippage: str = "5"
    sell_slippage: str = "auto"
    mev: str = "true"
    gas_level: str = "MEDIUM"
    # 移动止盈：+activate% 激活，从高点回撤 drop% 卖出，+take_profit% 直接止盈
    trailing_enabled: bool = True
    trailing_activate_pct: float = 30.0
    trailing_drop_pct: float = 10.0
    trailing_take_profit_pct: float = 50.0
    order_poll_timeout_seconds: int = 60

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TradeConfig":
        known = {name for name in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{key: value for key, value in data.items() if key in known and value is not None})


class BawError(RuntimeError):
    """baw CLI 执行失败。"""


class BawExecutor:
    """封装 baw CLI 调用：买入、卖出、止盈单管理。"""

    def __init__(self, config: TradeConfig, *, printer: Any = print) -> None:
        self.config = config
        self.printer = printer

    # ---- 底层调用 ----

    def _run(self, args: list[str], timeout: int = 60, retries: int = 1) -> dict[str, Any]:
        """执行 baw 子命令并解析 JSON 返回。

        网络类错误（NETWORK_ERROR / 连接断开）自动重试 ``retries`` 次，
        间隔 2 秒（币安 API 网络抖动常见，避免中间步骤失败丢状态）。
        """
        command = [self.config.baw_bin, *args, "--json"]
        if self.config.dry_run:
            self.printer(f"    [dry-run] {' '.join(command)}")
            return {"success": True, "dryRun": True, "command": " ".join(command)}
        last_error: BawError | None = None
        for attempt in range(retries + 1):
            try:
                completed = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
            except subprocess.TimeoutExpired:
                raise BawError(f"baw 命令超时({timeout}s): {' '.join(args)}") from None
            except OSError as exc:
                raise BawError(f"无法执行 baw 命令: {exc}") from None
            if completed.returncode != 0:
                detail = (completed.stderr or completed.stdout or "").strip()
                error = BawError(f"baw 命令失败: {' '.join(args)} -> {detail}")
            else:
                try:
                    parsed = json.loads(completed.stdout.strip() or "{}")
                except json.JSONDecodeError:
                    raise BawError(f"baw 返回不是有效 JSON: {completed.stdout[:200]}") from None
                if not isinstance(parsed, dict) or parsed.get("success") is not True:
                    error = BawError(f"baw 业务失败: {parsed}")
                else:
                    return parsed
            # 网络类错误重试，其它错误直接抛出
            if "NETWORK_ERROR" not in str(error) and "TLS" not in str(error) and "disconnect" not in str(error).lower():
                raise error
            last_error = error
            if attempt < retries:
                time.sleep(2.0)
        raise last_error if last_error is not None else BawError("baw 命令失败")

    def _order_status(self, order_id: str) -> str:
        result = self._run(["market-order", "list", "--orderId", order_id])
        data = result.get("data") or {}
        listing = data.get("list") or []
        if listing and isinstance(listing[0], dict):
            return str(listing[0].get("status") or "")
        # 单对象返回形式
        if isinstance(data, dict) and data.get("status"):
            return str(data["status"])
        return ""

    def _guard_tp_pct(self) -> float:
        """挂限价止盈单的比例（%）。

        移动止盈启用时挂「直接止盈比例」（默认 +50%）作为保险单，
        引擎离线也能止盈；未启用时挂普通止盈比例（+30%）。
        """
        if getattr(self.config, "trailing_enabled", False):
            return float(getattr(self.config, "trailing_take_profit_pct", 50.0))
        return float(self.config.take_profit_pct)

    def _token_balance(self, chain_id: str, token_address: str) -> float:
        """查钱包某代币余额（数量）。"""
        result = self._run(
            ["wallet", "balance", "--tokenAddress", token_address, "--binanceChainId", chain_id]
        )
        data = result.get("data") or []
        if isinstance(data, dict):
            data = data.get("list") or data.get("balances") or []
        if not isinstance(data, list):
            return 0.0
        for item in data:
            if not isinstance(item, dict):
                continue
            try:
                return float(item.get("balance") or item.get("amount") or 0)
            except (TypeError, ValueError):
                continue
        return 0.0

    def token_info(self, chain_id: str, token_address: str) -> dict[str, Any] | None:
        """查询钱包某代币的余额与当前市价（只读；钱包无该币时返回 None）。"""
        result = self._run(
            ["wallet", "balance", "--tokenAddress", token_address, "--binanceChainId", chain_id]
        )
        data = result.get("data") or []
        if isinstance(data, dict):
            data = data.get("list") or data.get("balances") or []
        if not isinstance(data, list):
            return None
        for item in data:
            if not isinstance(item, dict):
                continue
            try:
                return {
                    "balance": float(item.get("balance") or 0),
                    "price": float(item.get("price") or 0),
                }
            except (TypeError, ValueError):
                continue
        return None

    def wallet_prices(self, chain_id: str) -> dict[str, float]:
        """一次查询钱包全部代币的当前价格（{合约地址: 价格}），供高频监控复用。"""
        result = self._run(["wallet", "balance", "--binanceChainId", chain_id])
        data = result.get("data") or []
        prices: dict[str, float] = {}
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                address = item.get("address")
                if not address:
                    continue
                try:
                    prices[address] = float(item.get("price") or 0)
                except (TypeError, ValueError):
                    continue
        return prices

    def wallet_address(self, chain_id: str) -> str:
        """获取钱包在该链的地址（baw 查询，失败返回空串）。"""
        result = self._run(["wallet", "address"])
        for item in (result.get("data") or {}).get("addresses") or []:
            if isinstance(item, dict) and item.get("binanceChainId") == chain_id:
                return str(item.get("address") or "")
        return ""

    # ---- 买入 ----

    def buy(self, chain_id: str, contract_address: str, *, quote_usdt: float | None = None) -> dict[str, Any]:
        """市价买入 USDT（默认 buy_quote_usdt，可用 quote_usdt 覆盖），成交后挂 take_profit_pct% 限价止盈单。

        各步骤独立容错：买入成交但止盈单挂单失败时返回 ``ok=True``
        且 ``takeProfitStrategyId=None``、``tpError`` 携带原因，由引擎
        稍后补挂（避免网络抖动导致仓位游离）。
        """
        if not self.config.enabled:
            return {"ok": False, "detail": "自动交易未启用"}
        quote = float(self.config.buy_quote_usdt if quote_usdt is None else quote_usdt)
        usdt = _usdt(chain_id)
        # 0. 买入前查余额（计算本次买入增量，避免把历史游离仓位算进去）
        qty_before = 0.0
        try:
            qty_before = self._token_balance(chain_id, contract_address)
        except BawError:
            qty_before = 0.0
        # 1. 市价买入（网络错误自动重试）
        swap = self._run(
            [
                "market-order", "swap",
                "--fromTokenQty", str(quote),
                "--fromToken", usdt,
                "--toToken", contract_address,
                "--binanceChainId", chain_id,
                "--slippage", self.config.slippage,
                "--mev", self.config.mev,
                "--gasLevel", self.config.gas_level,
            ],
            retries=2,
        )
        if swap.get("dryRun"):
            return {"ok": True, "detail": "dry-run 已打印命令"}
        swap_data = swap.get("data") or {}
        order_id = str(swap_data.get("orderId") or "")
        if not order_id:
            return {"ok": False, "detail": f"下单未返回 orderId: {swap_data}"}
        # 2. 轮询到终态
        status = ""
        deadline = time.monotonic() + self.config.order_poll_timeout_seconds
        while time.monotonic() < deadline:
            try:
                status = self._order_status(order_id)
            except BawError as exc:
                if "NETWORK" in str(exc) or "TLS" in str(exc):
                    time.sleep(2.0)
                    continue
                raise
            if status in {"FINISHED", "FAILED"}:
                break
            time.sleep(2.0)
        if status != "FINISHED":
            return {
                "ok": False,
                "orderId": order_id,
                "failed": status == "FAILED",
                "detail": f"市价单未成交(status={status or '未知'}, orderId={order_id})",
            }
        # 3. 查币余额 + 计算成交均价（网络错误自动重试；按买入增量计算）
        try:
            token_qty_total = self._token_balance(chain_id, contract_address)
        except BawError as exc:
            # 买入已成交但余额查询失败：返回部分结果，由引擎稍后补挂止盈单
            return {
                "ok": True,
                "partial": True,
                "orderId": order_id,
                "entryPrice": None,
                "tokenQty": None,
                "takeProfitStrategyId": None,
                "detail": f"买入已成交但余额查询失败（待补挂止盈单）: {exc}",
            }
        token_qty = max(token_qty_total - qty_before, 0.0)
        if token_qty <= 0:
            token_qty = token_qty_total  # 增量不可用时退化为总余额
        entry_price = quote / token_qty if token_qty > 0 else None
        # 4. 挂限价止盈单（失败不整体失败，交引擎补挂）
        tp_strategy_id: str | None = None
        tp_error: str | None = None
        if entry_price is not None and token_qty > 0:
            try:
                tp_strategy_id = self.place_take_profit(chain_id, contract_address, token_qty, entry_price)
            except BawError as exc:
                tp_error = str(exc)
        return {
            "ok": True,
            "orderId": order_id,
            "quoteUsdt": quote,
            "entryPrice": entry_price,
            "tokenQty": token_qty,
            "takeProfitStrategyId": tp_strategy_id,
            "takeProfitPrice": entry_price * (1 + self._guard_tp_pct() / 100) if entry_price else None,
            "tpError": tp_error,
            "detail": "买入成交" if tp_strategy_id else f"买入成交但止盈单未挂: {tp_error}",
        }

    def place_take_profit(self, chain_id: str, contract_address: str, token_qty: float, entry_price: float) -> str:
        """挂限价止盈单（触发价 = 成交价 × 挂单比例），返回 strategyId。"""
        usdt = _usdt(chain_id)
        tp_price = entry_price * (1 + self._guard_tp_pct() / 100)
        tp = self._run(
            [
                "limit-order", "sell",
                "--triggerPrice", f"{tp_price:.10f}".rstrip("0").rstrip("."),
                "--fromTokenQty", f"{token_qty:.10f}".rstrip("0").rstrip("."),
                "--fromToken", contract_address,
                "--toToken", usdt,
                "--binanceChainId", chain_id,
                "--slippage", self.config.slippage,
            ],
            retries=2,
        )
        tp_data = tp.get("data") or {}
        strategy_id = str(tp_data.get("strategyId") or "")
        if not strategy_id:
            raise BawError(f"止盈单未返回 strategyId: {tp_data}")
        return strategy_id

    def ensure_take_profit(self, chain_id: str, contract_address: str, *, quote_usdt: float | None = None) -> str:
        """补挂止盈单：重新查余额计算成交价后挂单（用于买入成交但止盈单未挂的场景）。

        :param quote_usdt: 该仓位的实际投入 USDT（缺省回退到配置的基础买入额）。
        """
        token_qty = self._token_balance(chain_id, contract_address)
        if token_qty <= 0:
            raise BawError("钱包中该币余额为 0，无法补挂止盈单")
        quote = float(self.config.buy_quote_usdt if quote_usdt is None else quote_usdt)
        entry_price = quote / token_qty
        return self.place_take_profit(chain_id, contract_address, token_qty, entry_price)

    # ---- 卖出 ----

    def sell_all(self, chain_id: str, contract_address: str, *, take_profit_strategy_id: str | None = None) -> dict[str, Any]:
        """平仓：取消止盈单 → 市价全卖该币。"""
        if not self.config.enabled:
            return {"ok": False, "detail": "自动交易未启用"}
        usdt = _usdt(chain_id)
        # 1. 取消未成交的止盈单（幂等，已成交/不存在时忽略错误）
        if take_profit_strategy_id:
            try:
                self._run(["limit-order", "cancel", "--strategyId", take_profit_strategy_id])
            except BawError as exc:
                self.printer(f"    取消止盈单失败（忽略）: {exc}")
        # 2. 市价全卖（余额为 0 时补偿重试：买入线程可能还未成交到账）
        for attempt in range(3):
            token_qty = self._token_balance(chain_id, contract_address)
            if token_qty <= 0 and attempt < 2:
                # 买入可能仍在成交途中（开仓与平仓并发竞态），等 30 秒再试
                time.sleep(30.0)
                continue
            if token_qty <= 0:
                return {"ok": False, "detail": "钱包中该币余额为 0（买入未成交或止盈单已成交）"}
            sell = self._run(
                [
                    "market-order", "swap",
                    "--fromTokenQty", f"{token_qty:.10f}".rstrip("0").rstrip("."),
                    "--fromToken", contract_address,
                    "--toToken", usdt,
                    "--binanceChainId", chain_id,
                    "--slippage", getattr(self.config, "sell_slippage", "auto"),
                    "--mev", self.config.mev,
                    "--gasLevel", self.config.gas_level,
                ],
                retries=2,
            )
            if sell.get("dryRun"):
                return {"ok": True, "detail": "dry-run 已打印卖出命令"}
            sell_data = sell.get("data") or {}
            order_id = str(sell_data.get("orderId") or "")
            # 轮询到终态
            status = ""
            deadline = time.monotonic() + self.config.order_poll_timeout_seconds
            while time.monotonic() < deadline:
                try:
                    status = self._order_status(order_id)
                except BawError as exc:
                    if "NETWORK" in str(exc) or "TLS" in str(exc):
                        time.sleep(2.0)
                        continue
                    raise
                if status in {"FINISHED", "FAILED"}:
                    break
                time.sleep(2.0)
            return {
                "ok": status == "FINISHED",
                "orderId": order_id,
                "status": status,
                "detail": f"市价卖出{'成交' if status == 'FINISHED' else '未成交'}(status={status or '未知'})",
            }
        return {"ok": False, "detail": "钱包中该币余额为 0（买入未成交或止盈单已成交）"}

    # ---- 止盈单状态 ----

    def take_profit_order(self, chain_id: str, strategy_id: str) -> dict[str, Any]:
        """查限价止盈单详情（网络错误自动重试），返回订单 dict（查不到时为空 dict）。"""
        result = self._run(
            ["limit-order", "list", "--strategyId", strategy_id, "--binanceChainId", chain_id],
            retries=2,
        )
        data = result.get("data") or {}
        listing = data.get("list") or []
        if listing and isinstance(listing[0], dict):
            return listing[0]
        if isinstance(data, dict) and data.get("status"):
            return data
        return {}

    def take_profit_status(self, chain_id: str, strategy_id: str) -> str:
        """查限价止盈单状态（网络错误自动重试）。"""
        return str(self.take_profit_order(chain_id, strategy_id).get("status") or "")
