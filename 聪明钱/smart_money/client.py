"""币安 Web3 公开 API 客户端（聪明钱信号 + 代币安全审计）。

只封装只读的公开接口，均来自 Binance Skills Hub 官方 Skill：

- ``trading-signal``  聪明钱买卖信号（BSC + Solana）
- ``query-token-audit`` 代币合约安全审计（BSC / Solana / Base / Ethereum）

两个接口都无需 API Key。POST 均为只读查询，网络错误可安全重试。
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class Web3APIError(RuntimeError):
    """币安 Web3 公开接口错误（携带 HTTP 状态与业务 code）。"""

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


# trading-signal / query-token-audit Skill 的底层端点（见各自 SKILL.md）
SMART_MONEY_URL = "https://web3.binance.com/bapi/defi/v1/public/wallet-direct/buw/wallet/web/signal/smart-money/ai"
TOKEN_AUDIT_URL = "https://web3.binance.com/bapi/defi/v1/public/wallet-direct/security/token/audit"

# 聪明钱信号仅支持 BSC 与 Solana；代币审计额外支持 Base / Ethereum
SIGNAL_CHAINS = frozenset({"56", "CT_501"})
AUDIT_CHAINS = frozenset({"56", "CT_501", "8453", "1"})

USER_AGENT = "binance-web3/2.0 (Skill)"


class BinanceWeb3Client:
    """聪明钱信号与代币审计的只读客户端，带指数退避重试。"""

    # 429/5xx 可退避重试；307/308 为偶发重定向（币安风控/负载均衡），同样重试
    RETRYABLE_HTTP = frozenset({307, 308, 429, 500, 502, 503, 504})
    # 业务 code 100004 = 限流，退避后可重试
    RETRYABLE_BUSINESS = frozenset({"100004"})

    def __init__(
        self,
        *,
        timeout_seconds: float = 10.0,
        max_retries: int = 2,
        backoff_seconds: float = 0.5,
        user_agent: str = USER_AGENT,
        opener: Callable[..., Any] = urlopen,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.backoff_seconds = backoff_seconds
        self.user_agent = user_agent
        self._opener = opener

    def _post(self, url: str, payload: Mapping[str, Any], *, extra_headers: Mapping[str, str] | None = None) -> Any:
        """POST JSON 请求（payload 为 body），带指数退避重试。"""
        return self._request("POST", url, payload, extra_headers)

    def _get(self, url: str, *, extra_headers: Mapping[str, str] | None = None) -> Any:
        """GET 请求（query string 已拼在 URL 中），带指数退避重试。"""
        return self._request("GET", url, None, extra_headers)

    def _request(
        self,
        method: str,
        url: str,
        payload: Mapping[str, Any] | None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> Any:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "User-Agent": self.user_agent,
            "source": "agent",
        }
        if extra_headers:
            headers.update(extra_headers)
        request = Request(
            url,
            data=data,
            headers=headers,
            method=method,
        )
        retry_after_seconds: float | None = None
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                with self._opener(request, timeout=self.timeout_seconds) as response:
                    raw = response.read()
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    raise Web3APIError("接口返回不是有效 JSON") from None
                if not isinstance(parsed, dict):
                    raise Web3APIError("接口返回结构无效")
                code = parsed.get("code")
                if parsed.get("success") is not True:
                    code_str = str(code) if code is not None else None
                    if code_str in self.RETRYABLE_BUSINESS and attempt < self.max_retries:
                        last_error = Web3APIError(f"接口业务错误 code={code_str}（限流）", code=code_str)
                        time.sleep(min(self.backoff_seconds * (2**attempt), 10.0))
                        continue
                    raise Web3APIError(f"接口业务错误 code={code_str}", code=code_str)
                return parsed
            except HTTPError as exc:
                body = b""
                try:
                    body = exc.read()
                except OSError:
                    pass
                code: str | None = None
                try:
                    inner = json.loads(body.decode("utf-8"))
                    if isinstance(inner, dict):
                        code = str(inner.get("code")) if inner.get("code") is not None else None
                except (UnicodeDecodeError, json.JSONDecodeError):
                    pass
                last_error = Web3APIError(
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
                    raise last_error from None
            except (URLError, TimeoutError, OSError) as exc:
                last_error = Web3APIError(f"公开接口网络错误: {exc.__class__.__name__}")
                if attempt >= self.max_retries:
                    raise last_error from None
            time.sleep(
                min(
                    max(0.0, retry_after_seconds) if retry_after_seconds is not None else self.backoff_seconds * (2**attempt),
                    10.0,
                )
            )
        raise last_error or Web3APIError("公开接口请求失败")

    # ---- 聪明钱信号（trading-signal Skill）----

    def get_smart_money_signals(
        self,
        chain_id: str = "CT_501",
        *,
        page: int = 1,
        page_size: int = 50,
        smart_signal_type: str | None = None,
    ) -> list[dict[str, Any]]:
        """拉取链上聪明钱买卖信号。

        :param chain_id: 仅支持 ``"56"``（BSC）与 ``"CT_501"``（Solana）
        :param page: 页码，从 1 开始
        :param page_size: 每页条数，最大 100（上游会静默截断更大值）
        :param smart_signal_type: 信号类型过滤（如 ``"SMART_MONEY"``）；缺省返回全部
        """
        if chain_id not in SIGNAL_CHAINS:
            raise ValueError(f"不支持的 chainId: {chain_id}，仅支持 {sorted(SIGNAL_CHAINS)}")
        if not 1 <= page_size <= 100:
            raise ValueError("pageSize 必须在 1-100 之间（上游对更大值会静默截断）")
        payload: dict[str, Any] = {"chainId": chain_id, "page": page, "pageSize": page_size}
        if smart_signal_type:
            payload["smartSignalType"] = smart_signal_type
        result = self._post(SMART_MONEY_URL, payload)
        data = result.get("data")
        if not isinstance(data, list):
            raise Web3APIError("聪明钱信号响应结构无效")
        return [item for item in data if isinstance(item, dict)]

    # ---- 代币安全审计（query-token-audit Skill）----

    def audit_token(self, chain_id: str, contract_address: str) -> dict[str, Any]:
        """对代币合约做安全审计，返回 ``data`` 字段。

        仅当 ``hasResult`` 与 ``isSupported`` 同时为 ``true`` 时，
        ``riskLevelEnum`` / ``riskItems`` 等字段才可靠。
        """
        if chain_id not in AUDIT_CHAINS:
            raise ValueError(f"不支持的 chainId: {chain_id}，仅支持 {sorted(AUDIT_CHAINS)}")
        if not contract_address:
            raise ValueError("contractAddress 不能为空")
        result = self._post(
            TOKEN_AUDIT_URL,
            {
                "binanceChainId": chain_id,
                "contractAddress": contract_address,
                "requestId": str(uuid.uuid4()),
            },
        )
        data = result.get("data")
        if not isinstance(data, dict):
            raise Web3APIError("代币审计响应结构无效")
        return data
