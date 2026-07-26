# -*- coding: utf-8 -*-
"""分析止盈止损在30分钟内的时间分布"""
import json, re, os
from datetime import datetime
from collections import defaultdict

CACHE = r"c:\Users\baby\Desktop\LimeFinance\v7.1\sever\test\kline_cache.json"
LOG = r"c:\Users\baby\Desktop\LimeFinance\v7.1\sever\test\pusher.log"

pat = re.compile(r"\[(.{19})\] >>> .+? (LONG|SHORT) (\S+) @ ([\d.]+)")
sigs = []
with open(LOG, "r", encoding="utf-8") as f:
    for l in f:
        m = pat.search(l)
        if m:
            dt = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            sigs.append({"sym": m.group(3), "dir": m.group(2), "px": float(m.group(4)), "t": dt.timestamp()})

with open(CACHE, "r", encoding="utf-8") as f:
    kd = {int(k): v for k, v in json.load(f).items()}

TP, SL = 4.0, 5.0
tpv, slv = TP/100, SL/100

# 每分钟统计
minute_stats = {}  # minute -> {"tp": 0, "sl": 0, "tp_profit": 0, "sl_profit": 0}
hold_profit = 0.0
hold_count = 0

for i, s in enumerate(sigs):
    if i not in kd: continue
    kl = kd[i]
    entry = s["px"]
    d = s["dir"]
    triggered = False
    for j, (h, l, c) in enumerate(kl):
        m = j + 1
        if m not in minute_stats:
            minute_stats[m] = {"tp": 0, "sl": 0, "tp_p": 0.0, "sl_p": 0.0}
        if d == "LONG":
            if l <= entry*(1-slv):
                minute_stats[m]["sl"] += 1
                minute_stats[m]["sl_p"] -= SL
                triggered = True
                break
            if h >= entry*(1+tpv):
                minute_stats[m]["tp"] += 1
                minute_stats[m]["tp_p"] += TP
                triggered = True
                break
        else:
            if h >= entry*(1+slv):
                minute_stats[m]["sl"] += 1
                minute_stats[m]["sl_p"] -= SL
                triggered = True
                break
            if l <= entry*(1-tpv):
                minute_stats[m]["tp"] += 1
                minute_stats[m]["tp_p"] += TP
                triggered = True
                break
    if not triggered:
        f = kl[-1][2]
        p = (f-entry)/entry*100 if d=="LONG" else (entry-f)/entry*100
        hold_profit += p
        hold_count += 1

# 输出
print(f"TP={TP}% SL={SL}% | 信号={len(sigs)} K线={len(kd)}")
print(f"持有到期: {hold_count}次 平均={hold_profit/hold_count:+.2f}% 小计={hold_profit:+.2f}%")
print()
print(f"{'分钟':>4} {'止盈':>5} {'止损':>5} {'止盈盈亏':>10} {'止损盈亏':>10} {'净盈亏':>10} {'累计净盈亏':>12}")
print("-" * 70)

cum = 0
total_tp = total_sl = 0
total_tp_p = total_sl_p = 0.0

for m in range(1, 31):
    s = minute_stats.get(m, {"tp": 0, "sl": 0, "tp_p": 0.0, "sl_p": 0.0})
    net = s["tp_p"] + s["sl_p"]
    cum += net
    total_tp += s["tp"]
    total_sl += s["sl"]
    total_tp_p += s["tp_p"]
    total_sl_p += s["sl_p"]
    if s["tp"] > 0 or s["sl"] > 0:
        print(f"{m:>4}min {s['tp']:>5} {s['sl']:>5} {s['tp_p']:>+10.1f} {s['sl_p']:>+10.1f} {net:>+10.1f} {cum:>+12.1f}")

print("-" * 70)
print(f"{'合计':>4} {total_tp:>5} {total_sl:>5} {total_tp_p:>+10.1f} {total_sl_p:>+10.1f} {total_tp_p+total_sl_p:>+10.1f}")
print(f"\n持有到期小计: {hold_profit:+.2f}% ({hold_count}次)")
print(f"总净盈亏: {total_tp_p + total_sl_p + hold_profit:+.2f}%")

# 分段统计
print(f"\n=== 分段统计 ===")
buckets = [(1,5,"1-5min"), (6,10,"6-10min"), (11,15,"11-15min"), (16,20,"16-20min"), (21,25,"21-25min"), (26,30,"26-30min")]
for lo, hi, label in buckets:
    tp_c = sl_c = 0
    tp_p = sl_p = 0.0
    for m in range(lo, hi+1):
        s = minute_stats.get(m, {"tp": 0, "sl": 0, "tp_p": 0.0, "sl_p": 0.0})
        tp_c += s["tp"]; sl_c += s["sl"]
        tp_p += s["tp_p"]; sl_p += s["sl_p"]
    net = tp_p + sl_p
    wr = tp_c/(tp_c+sl_c)*100 if tp_c+sl_c > 0 else 0
    print(f"  {label:10s}: 止盈={tp_c:3d} 止损={sl_c:3d} 胜率={wr:.0f}% 净盈亏={net:+.1f}%")
