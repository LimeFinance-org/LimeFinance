"""S2 模型的 API 客户端：平台策略信号、持仓追踪、代币元数据、钱包持仓。

所有端点均从币安官方 ``@binance/agentic-wallet`` CLI 中逆向得到，公开可匿名调用：

- 平台策略信号（MEME_OFFICIAL）
- tracker 持仓查询（聪明钱 tagType=2 / KOL tagType=1）
- 代币元数据（拿创建人 DEV 地址）
- 单钱包持仓快照（监控 DEV 减仓）
"""

from __future__ import annotations

from typing import Any

from .client import BinanceWeb3Client, Web3APIError

# 平台策略信号（币安官方 meme/fomo 策略触发的信号）
PLATFORM_SIGNAL_URL = "https://www.binance.com/bapi/defi/v1/public/wallet-direct/custom-signal/meme/query"
# tracker 持仓查询（公开模式：tagType 1=KOL, 2=聪明钱）
TRACKER_TOKEN_URL = "https://www.binance.com/bapi/defi/v1/public/wallet-direct/tracker/wallet/token/query"
# 交易员排行榜（公开）
LEADERBOARD_URL = "https://www.binance.com/bapi/defi/v1/public/wallet-direct/market/leaderboard/query"
# 代币静态元数据（创建人地址等）
TOKEN_META_URL = "https://web3.binance.com/bapi/defi/v1/public/wallet-direct/buw/wallet/dex/market/token/meta/info/ai"
# 单钱包当前持仓快照
ADDRESS_POSITIONS_URL = "https://web3.binance.com/bapi/defi/v3/public/wallet-direct/buw/wallet/address/pnl/active-position-list/ai"

TAG_KOL = 1
TAG_SMART_MONEY = 2


class S2Client(BinanceWeb3Client):
    """S2 模型所需的全部公开接口（继承重试/错误处理）。"""

    def get_platform_signals(self, chain_id: str, *, page_size: int = 50) -> list[dict[str, Any]]:
        """拉取平台策略信号（MEME_OFFICIAL），含 goldenRate/winRate/策略名。"""
        result = self._post(PLATFORM_SIGNAL_URL, {"chainId": chain_id, "pageSize": page_size})
        data = result.get("data")
        if not isinstance(data, list):
            raise Web3APIError("平台策略信号响应结构无效")
        return [item for item in data if isinstance(item, dict)]

    def get_tracker_tokens(
        self,
        chain_id: str,
        tag_type: int,
        *,
        token_size: int = 70,
        period: str = "1m",
    ) -> list[dict[str, Any]]:
        """拉取 tracker 持仓数据：每个代币附带 addressList（地址级买卖/持仓明细）。

        :param tag_type: 1=KOL，2=聪明钱
        :param period: 1m / 5m / 1h / 4h / 24h（1m 最短，适合高频轮询）
        """
        if tag_type not in (TAG_KOL, TAG_SMART_MONEY):
            raise ValueError(f"无效 tagType: {tag_type}（1=KOL, 2=聪明钱）")
        result = self._post(
            TRACKER_TOKEN_URL,
            {
                "chainId": chain_id,
                "tagType": tag_type,
                "tokenSize": token_size,
                "period": period,
            },
        )
        data = result.get("data")
        if not isinstance(data, list):
            raise Web3APIError("tracker 持仓查询响应结构无效")
        return [item for item in data if isinstance(item, dict)]

    def get_token_meta(self, chain_id: str, contract_address: str) -> dict[str, Any]:
        """拉取代币静态元数据（含 creator 创建人地址）。"""
        result = self._get(
            f"{TOKEN_META_URL}?chainId={chain_id}&contractAddress={contract_address}"
        )
        data = result.get("data")
        if not isinstance(data, dict):
            raise Web3APIError("代币元数据响应结构无效")
        return data

    def get_address_positions(self, address: str, chain_id: str, *, offset: int = 0) -> list[dict[str, Any]]:
        """拉取单个钱包的当前持仓列表（监控 DEV 减仓用）。"""
        result = self._get(
            f"{ADDRESS_POSITIONS_URL}?address={address}&chainId={chain_id}&offset={offset}",
            extra_headers={"clienttype": "web", "clientversion": "1.2.0"},
        )
        data = result.get("data")
        if not isinstance(data, dict):
            raise Web3APIError("钱包持仓响应结构无效")
        listing = data.get("list")
        if not isinstance(listing, list):
            return []
        return [item for item in listing if isinstance(item, dict)]

    def get_leaderboard(
        self,
        chain_id: str,
        *,
        period: str = "7d",
        tag: str = "ALL",
        sort_by: int = 0,
        page: int = 0,
        size: int = 20,
    ) -> list[dict[str, Any]]:
        """拉取交易员排行榜（公开，含 KOL/聪明钱标签与 PnL）。"""
        query = (
            f"chainId={chain_id}&period={period}&tag={tag}"
            f"&sortBy={sort_by}&orderBy=0&page={page}&size={size}"
        )
        result = self._get(f"{LEADERBOARD_URL}?{query}")
        data = result.get("data")
        if isinstance(data, dict) and isinstance(data.get("data"), list):
            return [item for item in data["data"] if isinstance(item, dict)]
        raise Web3APIError("排行榜响应结构无效")
