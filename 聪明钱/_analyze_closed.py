"""分析已平仓订单：开仓/平仓手续费、毛利、净利润（只读）。

数据源：
- wallet tx-history：链上 swap 的 networkFee（gas，lamports）→ 市价单手续费
- limit-order list：止盈单 FINISHED 记录（triggerPrice/fromTokenQty/toTokenActualQty）
  止盈单由策略合约执行，不走钱包 tx-history，平仓成本用滑点差估算
- wallet balance：SOL 价格（手续费换算）+ 当前持仓（判定是否已平仓）
"""
import subprocess
import sys
import json
from datetime import datetime, timedelta, timezone
from collections import defaultdict

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

USDT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"


def baw(*args, timeout=90):
    cmd = ["baw.cmd", *args, "--json"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError(f"baw 失败: {(r.stderr or r.stdout).strip()[:300]}")
    return json.loads(r.stdout.strip() or "{}")


def main():
    bal = baw("wallet", "balance")
    sol_price = 77.0
    for item in bal.get("data") or []:
        if item.get("symbol") == "SOL":
            sol_price = float(item.get("price"))
    holding = {item.get("address") for item in bal.get("data") or [] if item.get("binanceChainId") == "CT_501"}

    # 链上交易（市价买卖 + gas 费）
    beijing = timezone(timedelta(hours=8))
    start_ms = int(datetime(2026, 8, 19, 0, 0, tzinfo=beijing).timestamp() * 1000)
    txh = baw("wallet", "tx-history", "--binanceChainId", "CT_501", "--size", "100", "--startTime", str(start_ms))
    txs = []
    for tx in (txh.get("data") or {}).get("transactions") or []:
        if tx.get("txType") != "swap" or tx.get("status") != "confirmed":
            continue
        for h in tx.get("txHashList") or []:
            fee = h.get("networkFee") or {}
            fee_sol = float(fee.get("feeValue") or 0) / 10 ** int(fee.get("feeTokenDecimals") or 9)
            inst = h.get("instructions") or {}
            sends = inst.get("send") or []
            recvs = inst.get("receive") or []
            s_token = (sends[0].get("tokenInfo") or {}).get("contractAddress") if sends else None
            s_amt = float(sends[0].get("amount") or 0) if sends else 0.0
            r_token = (recvs[0].get("tokenInfo") or {}).get("contractAddress") if recvs else None
            r_amt = float(recvs[0].get("amount") or 0) if recvs else 0.0
            txs.append({
                "time": tx.get("txTime", ""),
                "send_token": s_token, "send_amt": s_amt,
                "recv_token": r_token, "recv_amt": r_amt,
                "fee_usd": fee_sol * sol_price,
            })
    groups = defaultdict(lambda: {"buys": [], "sells": []})
    for tx in sorted(txs, key=lambda t: t["time"]):
        if tx["send_token"] == USDT:
            groups[tx["recv_token"]]["buys"].append(tx)
        elif tx["recv_token"] == USDT:
            groups[tx["send_token"]]["sells"].append(tx)

    # 止盈单 FINISHED 记录（策略执行平仓）
    lo = baw("limit-order", "list", "--binanceChainId", "CT_501")
    tp_closed = defaultdict(list)
    names = {}
    for order in (lo.get("data") or {}).get("list") or []:
        names[order.get("fromToken")] = order.get("fromTokenName")
        if order.get("status") == "FINISHED":
            token = order.get("fromToken")
            qty = float(order.get("fromTokenQty") or 0)
            trigger = float(order.get("triggerPrice") or 0)
            actual = float(order.get("toTokenActualQty") or 0)
            slip_fee = max(trigger * qty - actual, 0.0)
            tp_closed[token].append({
                "time": (order.get("updatedTime") or "")[11:16],
                "qty": qty, "trigger": trigger, "actual": actual, "slip_fee": slip_fee,
            })

    # 代币名称（含市价单记录）
    mo = baw("market-order", "list", "--pageSize", "50")
    for order in (mo.get("data") or {}).get("list") or []:
        names[order.get("toToken")] = order.get("toTokenName")
        names[order.get("fromToken")] = order.get("fromTokenName")

    print(f"SOL 价格（gas 换算基准）: {sol_price:.2f} USDT\n")
    rows = []
    all_tokens = set(groups) | set(tp_closed)
    for token in sorted(all_tokens):
        g = groups.get(token, {"buys": [], "sells": []})
        tps = tp_closed.get(token, [])
        name = names.get(token, token[:8])
        total_buy = sum(t["send_amt"] for t in g["buys"])
        buy_fee = sum(t["fee_usd"] for t in g["buys"])
        # 市价卖出部分
        total_sell = sum(t["recv_amt"] for t in g["sells"])
        sell_fee = sum(t["fee_usd"] for t in g["sells"])
        # 止盈单成交部分
        for tp in tps:
            total_sell += tp["actual"]
            sell_fee += tp["slip_fee"]
        gross = total_sell - total_buy
        net = gross - buy_fee - sell_fee
        if token in holding:
            rows.append(("OPEN", name, token, len(g["buys"]), total_buy, buy_fee,
                         len(g["sells"]) + len(tps), total_sell, sell_fee, gross, net))
        else:
            rows.append(("CLOSED", name, token, len(g["buys"]), total_buy, buy_fee,
                         len(g["sells"]) + len(tps), total_sell, sell_fee, gross, net))

    total_gross = total_fee = total_net = 0.0
    for kind, name, token, nbuy, buy_amt, buy_fee, nsell, sell_amt, sell_fee, gross, net in rows:
        if kind == "OPEN":
            print(f"--- {name} ({token[:8]}…) 【未平仓】")
            print(f"    买入 {nbuy} 笔 {buy_amt:.4f} USDT（开仓费 {buy_fee:.4f}）")
            if sell_amt:
                print(f"    已部分卖出 {sell_amt:.4f} USDT（费用 {sell_fee:.4f}）")
            print()
            continue
        total_gross += gross
        total_fee += buy_fee + sell_fee
        total_net += net
        print(f"--- {name} ({token[:8]}…)")
        print(f"    开仓: {nbuy} 笔买入，支出 {buy_amt:.4f} USDT，开仓手续费 {buy_fee:.4f} USDT")
        print(f"    平仓: {nsell} 笔卖出，回款 {sell_amt:.4f} USDT，平仓手续费 {sell_fee:.4f} USDT")
        print(f"    毛利 {gross:+.4f} USDT | 总手续费 {buy_fee + sell_fee:.4f} USDT | 净利润 {net:+.4f} USDT ({net / buy_amt * 100:+.1f}%)" if buy_amt else f"    毛利 {gross:+.4f} | 净利润 {net:+.4f}")
        print()
    print(f"===== 已平仓合计：毛利 {total_gross:+.4f} USDT | 总手续费 {total_fee:.4f} USDT | 净利润 {total_net:+.4f} USDT =====")
    print("\n注：市价单手续费为链上 gas；止盈单成交由策略合约执行（gas 不计入钱包），平仓手续费按滑点差（触发价×数量 - 实际回款）估算。")


if __name__ == "__main__":
    main()
