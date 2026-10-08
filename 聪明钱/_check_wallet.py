"""检测离线 Solana 钱包持仓（纯本地，直连 Solana RPC，不依赖币安）。

用法: python _check_wallet.py <钱包地址>
只读操作：查询 SOL 余额 + SPL 代币余额 + Jupiter 实时价格。
"""
import json
import sys
import time
import base64
import struct
from urllib.request import Request, urlopen
from urllib.error import URLError

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

RPC_URL = "https://api.mainnet-beta.solana.com"
TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58encode(data: bytes) -> str:
    """字节转 base58（Solana mint 地址编码）。"""
    n = int.from_bytes(data, "big")
    out = ""
    while n > 0:
        n, r = divmod(n, 58)
        out = B58[r] + out
    pad = 0
    for b in data:
        if b == 0:
            pad += 1
        else:
            break
    return "1" * pad + (out or "")


def rpc(method: str, params: list) -> dict:
    """JSON-RPC 调用，网络抖动自动重试 3 次。"""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    last_error = None
    for attempt in range(3):
        try:
            req = Request(
                RPC_URL,
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode())
        except (URLError, TimeoutError, OSError) as exc:
            last_error = exc
            time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"RPC 请求失败: {last_error}")


def get_sol_balance(address: str) -> float:
    result = rpc("getBalance", [address])
    return result["result"]["value"] / 1e9


def get_token_accounts(address: str) -> list[dict]:
    """返回 [{mint, amount, decimals}]。"""
    result = rpc(
        "getTokenAccountsByOwner",
        [address, {"programId": TOKEN_PROGRAM_ID}, {"encoding": "base64"}],
    )
    accounts = result["result"]["value"]
    tokens = []
    for acc in accounts:
        data = base64.b64decode(acc["account"]["data"][0])
        mint = b58encode(data[0:32])  # mint 在前 32 字节
        amount = struct.unpack("<Q", data[64:72])[0]  # amount 在偏移 64，u64 小端
        if amount > 0:
            tokens.append({"mint": mint, "amount": amount})
    return tokens


def get_prices(mints: list[str]) -> dict[str, float]:
    """Jupiter 批量查价（USD），返回 {mint: price}。"""
    if not mints:
        return {}
    ids = ",".join(mints)
    url = f"https://api.jup.ag/price/v2?ids={ids}"
    req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode())
    prices = {}
    for mint, info in (data.get("data") or {}).items():
        try:
            prices[mint] = float(info["price"])
        except (TypeError, ValueError, KeyError):
            continue
    return prices


def main() -> None:
    if len(sys.argv) < 2:
        print("用法: python _check_wallet.py <钱包地址>")
        raise SystemExit(2)
    address = sys.argv[1].strip()

    # SOL 余额
    sol = get_sol_balance(address)
    print(f"===== 钱包 {address[:8]}… =====")
    print(f"SOL: {sol:.6f} SOL")

    # SPL 代币
    tokens = get_token_accounts(address)
    if not tokens:
        print("无 SPL 代币持仓")
        return
    mints = [t["mint"] for t in tokens]
    prices = get_prices(mints)
    total_usd = 0.0
    print(f"\n代币持仓 {len(tokens)} 个:")
    for t in tokens:
        mint = t["mint"]
        price = prices.get(mint)
        amount = t["amount"]
        usd = amount * price if price else None
        if usd:
            total_usd += usd
        print(f"  mint={mint}  数量={amount:.6f}  价格={f'${price:.8f}' if price else '-'}  估值={f'${usd:.2f}' if usd else '-'}")
    print(f"\n代币合计估值: ${total_usd:.2f}")


if __name__ == "__main__":
    main()
