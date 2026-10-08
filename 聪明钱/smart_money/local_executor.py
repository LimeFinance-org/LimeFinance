"""离线 Solana 钱包交易执行器：本地签名 + Jupiter 路由 + RPC 广播。

私钥配置：项目根目录 .env 文件（加入 .gitignore，勿提交）
    PRIVATE_KEY=<base58 私钥>

功能：
- get_balance: SOL / SPL 代币余额
- quote: Jupiter 最优路由报价
- swap: 买入/卖出代币（本地签名，私钥不联网）
- transfer_sol: SOL 转账
"""
from __future__ import annotations

import base64
import json
import os
import struct
import time
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen
from urllib.error import URLError

from solders.keypair import Keypair
from solders.transaction import VersionedTransaction

RPC_URL = "https://api.mainnet-beta.solana.com"
JUP_QUOTE_URL = "https://quote-api.jup.ag/v6/quote"
JUP_SWAP_URL = "https://quote-api.jup.ag/v6/swap"
TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"

# 常用 mint
SOL_MINT = "So11111111111111111111111111111111111111111"
USDT_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"


def _post(url: str, payload: dict | None = None, timeout: int = 30) -> dict:
    body = json.dumps(payload).encode() if payload is not None else None
    req = Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    for attempt in range(3):
        try:
            with urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode())
        except (URLError, TimeoutError, OSError):
            time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"请求失败: {url[:80]}")


def _get(url: str, timeout: int = 30) -> dict:
    req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    for attempt in range(3):
        try:
            with urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode())
        except (URLError, TimeoutError, OSError):
            time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"请求失败: {url[:80]}")


def _rpc(method: str, params: list) -> dict:
    return _post(RPC_URL, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})


def load_keypair(env_path: str | None = None) -> Keypair:
    """从 .env 读取 PRIVATE_KEY（base58），失败时明确报错。"""
    path = Path(env_path) if env_path else Path(__file__).resolve().parent.parent / ".env"
    if not path.is_file():
        raise RuntimeError(f"缺少 {path}（内容: PRIVATE_KEY=<base58私钥>）")
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("PRIVATE_KEY="):
            secret = line.split("=", 1)[1].strip().strip('"').strip("'")
            if not secret:
                raise RuntimeError(".env 中 PRIVATE_KEY 为空")
            return Keypair.from_base58_string(secret)
    raise RuntimeError(".env 中未找到 PRIVATE_KEY")


def get_sol_balance(address: str) -> float:
    result = _rpc("getBalance", [address])
    return result["result"]["value"] / 1e9


def get_token_balance(address: str, mint: str, decimals: int | None = None) -> float:
    """查询某 SPL 代币余额（自动解析 decimals）。"""
    result = _rpc(
        "getTokenAccountsByOwner",
        [address, {"mint": mint}, {"encoding": "jsonParsed"}],
    )
    accounts = result["result"]["value"]
    if not accounts:
        return 0.0
    parsed = accounts[0]["account"]["data"]["parsed"]["info"]
    amount = float(parsed["tokenAmount"]["amount"])
    dec = decimals if decimals is not None else int(parsed["tokenAmount"]["decimals"])
    return amount / (10**dec)


def jupiter_quote(
    input_mint: str,
    output_mint: str,
    amount: int,  # 最小单位（lamports / token 最小单位）
    slippage_bps: int = 100,  # 1% = 100
) -> dict:
    url = (
        f"{JUP_QUOTE_URL}?inputMint={input_mint}&outputMint={output_mint}"
        f"&amount={amount}&slippageBps={slippage_bps}"
    )
    return _get(url)


def jupiter_swap(keypair: Keypair, quote_response: dict) -> str:
    """用报价构建交易 → 本地签名 → 广播，返回交易签名。"""
    payload = {
        "quoteResponse": quote_response,
        "userPublicKey": str(keypair.pubkey()),
        "wrapAndUnwrapSol": True,
        "dynamicComputeUnitLimit": True,
    }
    data = _post(JUP_SWAP_URL, payload)
    tx_b64 = data.get("swapTransaction")
    if not tx_b64:
        raise RuntimeError(f"Jupiter 未返回交易: {data}")
    raw = base64.b64decode(tx_b64)
    tx = VersionedTransaction.from_bytes(raw)
    signed = tx.sign([keypair])
    result = _rpc("sendTransaction", [
        base64.b64encode(bytes(signed)).decode(),
        {"encoding": "base64", "preflightCommitment": "confirmed"},
    ])
    if "result" not in result:
        raise RuntimeError(f"广播失败: {result}")
    return result["result"]


def buy(keypair: Keypair, token_mint: str, sol_amount: float, slippage_bps: int = 500) -> str:
    """用 SOL 买入代币（meme 币建议 5% 滑点）。返回交易签名。"""
    lamports = int(sol_amount * 1e9)
    quote = jupiter_quote(SOL_MINT, token_mint, lamports, slippage_bps)
    return jupiter_swap(keypair, quote)


def sell(keypair: Keypair, token_mint: str, token_amount: int, slippage_bps: int = 500) -> str:
    """卖出代币换 SOL（token_amount 为最小单位整数）。返回交易签名。"""
    quote = jupiter_quote(token_mint, SOL_MINT, token_amount, slippage_bps)
    return jupiter_swap(keypair, quote)


if __name__ == "__main__":
    kp = load_keypair()
    addr = str(kp.pubkey())
    print(f"钱包: {addr}")
    print(f"SOL 余额: {get_sol_balance(addr):.6f} SOL")
    print(f"USDC 余额: {get_token_balance(addr, USDC_MINT):.4f}")
