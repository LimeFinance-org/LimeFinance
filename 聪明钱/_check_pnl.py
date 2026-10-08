if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def baw(*args: str, timeout: int = 90) -> dict:
    cmd = ["baw.cmd", *args, "--json"]
    completed = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if completed.returncode != 0:
        raise RuntimeError(f"baw 失败: {(completed.stderr or completed.stdout).strip()}")
    return json.loads(completed.stdout.strip() or "{}")


def main() -> None:
    try:
        addr = baw("wallet", "address")
        addresses = (addr.get("data") or {}).get("addresses") or []
        if addresses:
            print("===== 钱包地址 =====")
            for item in addresses:
                if not isinstance(item, dict):
                    continue
                chain_name = item.get("chainName")
                address = item.get("address")
                print(f"  {chain_name:<10} {address}")
            print()
    except Exception as exc:
        print(f"钱包地址查询失败: {exc}")
        print()
    bal = baw("wallet", "balance")
    items = bal.get("data") or []
    print("===== 钱包余额 =====")
    total = 0.0
    rows = []
    for item in items:
        if not isinstance(item, dict):
            continue
        symbol = item.get("symbol")
        chain = item.get("binanceChainId")
        balance = float(item.get("balance") or 0)
        price = float(item.get("price") or 0)
        value = float(item.get("value") or 0)
        total += value
        rows.append((symbol, chain, balance, price, value))
    for symbol, chain, balance, price, value in rows:
        print(f"  {symbol:<12} [{chain}]  余额 {balance:<20.10g}  价格 {price:<15.10g}  价值 {value:.4f} USDT")
    print(f"  合计价值: {total:.4f} USDT")
    print()
    try:
        tp = baw("limit-order", "list", "--binanceChainId", "CT_501")
        orders = tp.get("data") or {}
        listing = orders.get("list") if isinstance(orders, dict) else orders
        print("===== 止盈单（CT_501）=====")
        if isinstance(listing, list) and listing:
            for order in listing:
                if isinstance(order, dict):
                    status = order.get("status")
                    name = order.get("fromTokenName")
                    qty = order.get("fromTokenQty")
                    trigger = order.get("triggerPrice")
                    sid = order.get("strategyId")
                    print(f"  [{status}] {name:<12} 数量 {qty}  触发价 {trigger}  strategyId={sid}")
        else:
            print(json.dumps(tp, ensure_ascii=False, indent=2)[:2000])
    except Exception as exc:
        print(f"止盈单查询失败: {exc}")
    print()
    try:
        mo = baw("market-order", "list", "--pageSize", "50")
        orders = mo.get("data") or {}
        listing = orders.get("list") if isinstance(orders, dict) else orders
        print("===== 市价单成交记录（最近50条）=====")
        if isinstance(listing, list) and listing:
            for order in listing:
                if isinstance(order, dict):
                    print(json.dumps(order, ensure_ascii=False))
        else:
            print(json.dumps(mo, ensure_ascii=False, indent=2)[:2000])
    except Exception as exc:
        print(f"市价单查询失败: {exc}")


if __name__ == "__main__":
    main()
