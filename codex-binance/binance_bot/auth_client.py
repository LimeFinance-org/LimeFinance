"""HMAC-signed USDⓈ-M REST client.

Only this module knows how to use the API secret.  It never logs signed query
strings, request headers, response bodies containing account data, or the
secret itself.  Mutating requests are never retried automatically because a
timeout can mean that the exchange accepted the order.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .client import BinanceAPIError, BinancePublicClient


class UnknownExecutionError(BinanceAPIError):
    """A mutation may have reached the matching engine but its response is unknown."""

    def __init__(self, message: str, *, status: int | None = None, code: int | None = None) -> None:
        super().__init__(message, status=status, code=code, unknown_execution=True)


def _error_payload(body: bytes) -> tuple[int | None, str | None]:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, None
    if isinstance(payload, dict):
        code = payload.get("code")
        message = payload.get("msg")
        return (code if isinstance(code, int) else None, message if isinstance(message, str) else None)
    return None, None


class BinanceSignedClient(BinancePublicClient):
    """Signed account/order client with server-time synchronization."""

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        base_url: str = "https://fapi.binance.com",
        *,
        timeout_seconds: float = 10.0,
        max_retries: int = 2,
        backoff_seconds: float = 0.5,
        recv_window_ms: int = 5000,
        time_sync_interval_seconds: int = 300,
        opener: Any = urlopen,
    ) -> None:
        if not api_key or not api_secret:
            raise ValueError("私有客户端需要非空 API key 和 secret")
        super().__init__(
            base_url,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            backoff_seconds=backoff_seconds,
            opener=opener,
        )
        self.api_key = api_key
        self._api_secret = api_secret
        self.recv_window_ms = recv_window_ms
        self.time_sync_interval_seconds = time_sync_interval_seconds
        self.server_time_offset_ms = 0
        self._last_time_sync_monotonic = 0.0

    def _needs_time_sync(self) -> bool:
        return time.monotonic() - self._last_time_sync_monotonic >= self.time_sync_interval_seconds

    def sync_server_time(self) -> int:
        before = int(time.time() * 1000)
        response = super()._get("/fapi/v1/time", {})
        after = int(time.time() * 1000)
        if not isinstance(response, dict) or not isinstance(response.get("serverTime"), int):
            raise BinanceAPIError("服务器时间响应结构无效")
        midpoint = (before + after) // 2
        self.server_time_offset_ms = int(response["serverTime"]) - midpoint
        self._last_time_sync_monotonic = time.monotonic()
        return self.server_time_offset_ms

    def _signed_payload(self, params: Mapping[str, Any]) -> str:
        if self._needs_time_sync():
            self.sync_server_time()
        # ``None`` means "parameter omitted" for the public client as well as
        # for Binance's REST API.  Sending the literal string ``None`` can make
        # optional signed filters (for example income time bounds) invalid and
        # also changes the HMAC payload unexpectedly.
        payload = {key: value for key, value in params.items() if value is not None}
        payload.setdefault("recvWindow", self.recv_window_ms)
        payload.setdefault("timestamp", int(time.time() * 1000) + self.server_time_offset_ms)
        encoded = urlencode(payload, doseq=True)
        signature = hmac.new(self._api_secret.encode("utf-8"), encoded.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{encoded}&signature={signature}"

    def _signed_request(
        self,
        method: str,
        path: str,
        params: Mapping[str, Any] | None = None,
        *,
        mutation: bool = False,
        time_retry: bool = True,
    ) -> Any:
        params = params or {}
        time_retried = False
        safe_retries = 0
        while True:
            encoded = self._signed_payload(params)
            headers = {
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "LimeFinance-dry-run/0.1",
                "X-MBX-APIKEY": self.api_key,
            }
            url = f"{self.base_url}{path}"
            data: bytes | None = None
            if method.upper() in {"GET", "DELETE"}:
                url = f"{url}?{encoded}"
            else:
                data = encoded.encode("utf-8")
            request = Request(url, data=data, headers=headers, method=method.upper())
            retry_after_seconds: float | None = None
            try:
                with self._opener(request, timeout=self.timeout_seconds) as response:
                    raw = response.read()
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    raise BinanceAPIError("私有接口返回不是有效 JSON") from None
                if isinstance(payload, dict) and isinstance(payload.get("code"), int) and payload["code"] < 0:
                    code = payload["code"]
                    message = payload.get("msg") if isinstance(payload.get("msg"), str) else "接口错误"
                    if code == -1021 and time_retry and not time_retried:
                        self.sync_server_time()
                        time_retried = True
                        continue
                    if mutation and code in {-1006, -1007}:
                        raise UnknownExecutionError(
                            f"私有变更接口 code={code}，执行结果未知: {message}",
                            code=code,
                        )
                    raise BinanceAPIError(f"私有接口错误 code={code}: {message}", code=code)
                return payload
            except HTTPError as exc:
                body = b""
                try:
                    body = exc.read()
                except OSError:
                    pass
                code, message = _error_payload(body)
                if code == -1021 and time_retry and not time_retried:
                    self.sync_server_time()
                    time_retried = True
                    continue
                if mutation and code in {-1006, -1007}:
                    raise UnknownExecutionError(
                        f"私有变更接口 code={code}，执行结果未知" + (f": {message}" if message else ""),
                        status=exc.code,
                        code=code,
                    ) from None
                if mutation and exc.code >= 500:
                    raise UnknownExecutionError(
                        f"私有变更请求 HTTP {exc.code}，执行结果未知",
                        status=exc.code,
                        code=code,
                    ) from None
                if not mutation and exc.code in self.RETRYABLE_HTTP and safe_retries < self.max_retries:
                    try:
                        header = exc.headers.get("Retry-After") if exc.headers else None
                        retry_after_seconds = float(header) if header is not None else None
                    except (TypeError, ValueError):
                        retry_after_seconds = None
                    time.sleep(
                        min(
                            max(0.0, retry_after_seconds)
                            if retry_after_seconds is not None
                            else self.backoff_seconds * (2**safe_retries),
                            10.0,
                        )
                    )
                    safe_retries += 1
                    continue
                detail = f" code={code}" if code is not None else ""
                if message:
                    detail += f": {message}"
                raise BinanceAPIError(f"私有接口 HTTP {exc.code}{detail}", status=exc.code, code=code) from None
            except (URLError, TimeoutError, OSError) as exc:
                if mutation:
                    raise UnknownExecutionError(
                        f"私有变更请求网络错误 {exc.__class__.__name__}，执行结果未知"
                    ) from None
                if safe_retries >= self.max_retries:
                    raise BinanceAPIError(f"私有接口网络错误: {exc.__class__.__name__}") from None
                time.sleep(min(self.backoff_seconds * (2**safe_retries), 10.0))
                safe_retries += 1

    # Read-only account and reconciliation endpoints.
    def get_account(self) -> dict[str, Any]:
        result = self._signed_request("GET", "/fapi/v3/account")
        if not isinstance(result, dict):
            raise BinanceAPIError("账户响应结构无效")
        return result

    def get_balance(self) -> list[dict[str, Any]]:
        result = self._signed_request("GET", "/fapi/v3/balance")
        if not isinstance(result, list):
            raise BinanceAPIError("余额响应结构无效")
        return [item for item in result if isinstance(item, dict)]

    def get_position_risk(self, symbol: str | None = None) -> list[dict[str, Any]]:
        params = {"symbol": symbol} if symbol else {}
        result = self._signed_request("GET", "/fapi/v3/positionRisk", params)
        if not isinstance(result, list):
            raise BinanceAPIError("持仓风险响应结构无效")
        return [item for item in result if isinstance(item, dict)]

    def get_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        params = {"symbol": symbol} if symbol else {}
        result = self._signed_request("GET", "/fapi/v1/openOrders", params)
        if not isinstance(result, list):
            raise BinanceAPIError("当前挂单响应结构无效")
        return [item for item in result if isinstance(item, dict)]

    def get_open_algo_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        """Return open conditional Algo orders used for exchange-side exits.

        Binance moved USDⓈ-M ``STOP_MARKET``/``TAKE_PROFIT_MARKET`` protection
        orders to ``/fapi/v1/algoOrder``.  They are not included by the
        ordinary ``openOrders`` endpoint, so reconciliation must query this
        endpoint separately.
        """

        params: dict[str, Any] = {"algoType": "CONDITIONAL"}
        if symbol:
            params["symbol"] = symbol
        result = self._signed_request("GET", "/fapi/v1/openAlgoOrders", params)
        if not isinstance(result, list):
            raise BinanceAPIError("当前 Algo 挂单响应结构无效")
        return [item for item in result if isinstance(item, dict)]

    def get_algo_order(
        self,
        symbol: str | None = None,
        *,
        algo_id: int | str | None = None,
        client_algo_id: str | None = None,
    ) -> dict[str, Any]:
        if (algo_id is None) == (client_algo_id is None):
            raise ValueError("algo_id 与 client_algo_id 必须且只能提供一个")
        # Query Algo Order is keyed by algoId/clientAlgoId; unlike the open
        # list endpoint, Binance does not document symbol/algoType filters
        # here, so do not send the symbol merely because the caller knows it.
        params: dict[str, Any] = {}
        if algo_id is not None:
            params["algoId"] = algo_id
        else:
            params["clientAlgoId"] = client_algo_id
        result = self._signed_request("GET", "/fapi/v1/algoOrder", params)
        if not isinstance(result, dict):
            raise BinanceAPIError("Algo 订单响应结构无效")
        return result

    def get_position_mode(self) -> str:
        result = self._signed_request("GET", "/fapi/v1/positionSide/dual")
        if not isinstance(result, dict):
            raise BinanceAPIError("持仓模式响应结构无效")
        return "HEDGE" if bool(result.get("dualSidePosition")) else "ONE_WAY"

    def get_order(
        self,
        symbol: str,
        *,
        order_id: int | None = None,
        client_order_id: str | None = None,
    ) -> dict[str, Any]:
        if (order_id is None) == (client_order_id is None):
            raise ValueError("order_id 与 client_order_id 必须且只能提供一个")
        params: dict[str, Any] = {"symbol": symbol}
        if order_id is not None:
            params["orderId"] = order_id
        else:
            params["origClientOrderId"] = client_order_id
        result = self._signed_request("GET", "/fapi/v1/order", params)
        if not isinstance(result, dict):
            raise BinanceAPIError("订单响应结构无效")
        return result

    def get_income(self, *, start_time_ms: int | None = None, end_time_ms: int | None = None, limit: int = 100) -> list[dict[str, Any]]:
        params = {"startTime": start_time_ms, "endTime": end_time_ms, "limit": limit}
        result = self._signed_request("GET", "/fapi/v1/income", params)
        if not isinstance(result, list):
            raise BinanceAPIError("资金流水响应结构无效")
        return [item for item in result if isinstance(item, dict)]

    def get_user_trades(self, symbol: str, *, limit: int = 100) -> list[dict[str, Any]]:
        result = self._signed_request("GET", "/fapi/v1/userTrades", {"symbol": symbol, "limit": limit})
        if not isinstance(result, list):
            raise BinanceAPIError("用户成交响应结构无效")
        return [item for item in result if isinstance(item, dict)]

    def get_exchange_info(self) -> dict[str, Any]:
        result = super()._get("/fapi/v1/exchangeInfo", {})
        if not isinstance(result, dict):
            raise BinanceAPIError("交易规则响应结构无效")
        return result

    def get_leverage_bracket(self, symbol: str | None = None) -> list[dict[str, Any]]:
        params = {"symbol": symbol} if symbol else {}
        result = self._signed_request("GET", "/fapi/v1/leverageBracket", params)
        if not isinstance(result, list):
            raise BinanceAPIError("杠杆分层响应结构无效")
        return [item for item in result if isinstance(item, dict)]

    # Mutating endpoints. Callers must pass through an execution policy.
    def place_order(self, params: Mapping[str, Any]) -> dict[str, Any]:
        result = self._signed_request("POST", "/fapi/v1/order", params, mutation=True)
        if not isinstance(result, dict):
            raise BinanceAPIError("下单响应结构无效")
        return result

    def place_algo_order(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """Place a signed USDⓈ-M conditional Algo order.

        The caller supplies ``type`` (for example ``STOP_MARKET``),
        ``triggerPrice`` and ``clientAlgoId``.  ``algoType`` defaults to the
        only type currently used by this bot: ``CONDITIONAL``.
        """

        payload = dict(params)
        payload.setdefault("algoType", "CONDITIONAL")
        result = self._signed_request("POST", "/fapi/v1/algoOrder", payload, mutation=True)
        if not isinstance(result, dict):
            raise BinanceAPIError("Algo 下单响应结构无效")
        return result

    def cancel_algo_order(
        self,
        symbol: str | None = None,
        *,
        algo_id: int | str | None = None,
        client_algo_id: str | None = None,
    ) -> dict[str, Any]:
        if (algo_id is None) == (client_algo_id is None):
            raise ValueError("algo_id 与 client_algo_id 必须且只能提供一个")
        # Cancel Algo Order is also keyed solely by algoId/clientAlgoId.
        params: dict[str, Any] = {}
        if algo_id is not None:
            params["algoId"] = algo_id
        else:
            params["clientAlgoId"] = client_algo_id
        result = self._signed_request("DELETE", "/fapi/v1/algoOrder", params, mutation=True)
        if not isinstance(result, dict):
            raise BinanceAPIError("撤销 Algo 订单响应结构无效")
        return result

    def cancel_order(self, symbol: str, *, order_id: int | None = None, client_order_id: str | None = None) -> dict[str, Any]:
        if (order_id is None) == (client_order_id is None):
            raise ValueError("order_id 与 client_order_id 必须且只能提供一个")
        params: dict[str, Any] = {"symbol": symbol}
        if order_id is not None:
            params["orderId"] = order_id
        else:
            params["origClientOrderId"] = client_order_id
        result = self._signed_request("DELETE", "/fapi/v1/order", params, mutation=True)
        if not isinstance(result, dict):
            raise BinanceAPIError("撤单响应结构无效")
        return result

    def cancel_all_open_orders(self, symbol: str) -> dict[str, Any]:
        result = self._signed_request("DELETE", "/fapi/v1/allOpenOrders", {"symbol": symbol}, mutation=True)
        if not isinstance(result, dict):
            raise BinanceAPIError("撤销全部挂单响应结构无效")
        return result

    def change_leverage(self, symbol: str, leverage: int) -> dict[str, Any]:
        result = self._signed_request("POST", "/fapi/v1/leverage", {"symbol": symbol, "leverage": leverage}, mutation=True)
        if not isinstance(result, dict):
            raise BinanceAPIError("杠杆响应结构无效")
        return result
