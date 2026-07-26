# -*- coding: utf-8 -*-
"""从 pusher.log 提取信号, 拉K线, 模拟1:1止盈止损的先到先得"""
import re, requests, time, sys
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

OUTPUT_FILE = r"c:\Users\baby\Desktop\LimeFinance\v7.1\sever\test\ratio_results.txt"

FAPI = "https://fapi.binance.com"
PUSHER_LOG = r"c:\Users\baby\Desktop\LimeFinance\v7.1\sever\test\pusher.log"
RATIOS = [0.3, 0.5, 0.8, 1.0, 1.2, 1.5, 2.0, 3.0]

def parse_signals():
    pat = re.compile(r"\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] >>> 推送 (LONG|SHORT) (\S+) @ ([\d.]+)")
    sigs = []
    with open(PUSHER_LOG, "r", encoding="utf-8") as f:
        for line in f:
            m = pat.search(line)
            if m:
                dt = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
                sigs.append({"symbol": m.group(3), "direction": m.group(2),
                             "price": float(m.group(4)), "time": dt.timestamp()})
    return sigs

def fetch_klines(symbol, start_ms):
    end_ms = start_ms + 30 * 60 * 1000
    try:
        r = requests.get(f"{FAPI}/fapi/v1/klines",
                         params={"symbol": symbol, "interval": "1m",
                                 "startTime": start_ms, "endTime": end_ms, "limit": 35},
                         timeout=10)
        k = r.json()
    except:
        return None
    if not isinstance(k, list) or len(k) < 5:
        return None
    return k

def simulate(entry, direction, klines, pct):
    p = pct / 100.0
    for k in klines:
        h, l = float(k[2]), float(k[3])
        if direction == "LONG":
            if l <= entry * (1 - p): return "SL", -pct
            if h >= entry * (1 + p): return "TP", pct
        else:
            if h >= entry * (1 + p): return "SL", -pct
            if l <= entry * (1 - p): return "TP", pct
    final = float(klines[-1][4])
    profit = (final - entry) / entry * 100 if direction == "LONG" else (entry - final) / entry * 100
    return "HOLD", profit

def main():
    sigs = parse_signals()
    print(f"信号数: {len(sigs)}")
    print(f"时间: {datetime.fromtimestamp(sigs[0]['time'])} ~ {datetime.fromtimestamp(sigs[-1]['time'])}")
    print("\n拉取K线...")
    klines_data = {}
    done = fail = 0
    def fetch_one(i, sig):
        kl = fetch_klines(sig["symbol"], int(sig["time"] * 1000))
        return i, kl
    with ThreadPoolExecutor(max_workers=20) as ex:
        futs = {ex.submit(fetch_one, i, s): i for i, s in enumerate(sigs)}
        for fut in as_completed(futs):
            try:
                i, kl = fut.result()
                if kl:
                    klines_data[i] = kl
                    done += 1
                else:
                    fail += 1
            except:
                fail += 1
            if (done + fail) % 200 == 0:
                print(f"  {done+fail}/{len(sigs)} (ok={done} fail={fail})")
    print(f"完成: ok={done} fail={fail}\n")

    lines = []
    for pct in RATIOS:
        tp = sl = hold = 0
        total_p = 0.0
        hold_p = []
        for i, sig in enumerate(sigs):
            if i not in klines_data:
                continue
            et, p = simulate(sig["price"], sig["direction"], klines_data[i], pct)
            if et == "TP": tp += 1
            elif et == "SL": sl += 1
            else:
                hold += 1
                hold_p.append(p)
            total_p += p
        total = tp + sl + hold
        trig = tp + sl
        wr = tp / trig * 100 if trig > 0 else 0
        lines.append(f"=== {pct:.1f}% / {pct:.1f}% (1:1) ===")
        lines.append(f"  止盈={tp} 止损={sl} 持有={hold} 总={total}")
        lines.append(f"  触发率={trig}/{total}={trig/total*100:.1f}%  胜率={wr:.1f}%")
        lines.append(f"  累计={total_p:+.2f}%  期望={total_p/total:+.3f}%/单")
        if hold_p:
            lines.append(f"  持有平均={sum(hold_p)/len(hold_p):+.2f}%")
        lines.append("")

    output = "\n".join(lines)
    print(output)
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        f.write(f"信号数: {len(sigs)}\n")
        f.write(f"K线成功: {done} 失败: {fail}\n\n")
        f.write(output)
    print(f"\n结果已保存到: {OUTPUT_FILE}")

if __name__ == "__main__":
    main()
