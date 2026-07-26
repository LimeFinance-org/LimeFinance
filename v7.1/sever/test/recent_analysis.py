# -*- coding: utf-8 -*-
"""分析昨天中午到现在的信号 (修复版)"""
import re, json
from datetime import datetime
from collections import Counter

CACHE = r"c:\Users\baby\Desktop\LimeFinance\v7.1\sever\test\kline_cache.json"
LOG = r"c:\Users\baby\Desktop\LimeFinance\v7.1\sever\test\pusher.log"

pat = re.compile(r"\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] >>> 推送 (LONG|SHORT) (\S+) @ ([\d.]+)")
sigs = []
with open(LOG, "r", encoding="utf-8") as f:
    for l in f:
        m = pat.search(l)
        if m:
            dt = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            sigs.append({"sym": m.group(3), "dir": m.group(2), "px": float(m.group(4)), "time": dt})

start = datetime(2026, 7, 22, 12, 0, 0)
recent = [s for s in sigs if s["time"] >= start]

print(f"总信号: {len(sigs)} | 7/22 12:00~: {len(recent)}")
print(f"时间: {recent[0]['time']} ~ {recent[-1]['time']}")
lo = sum(1 for s in recent if s["dir"]=="LONG")
sh = sum(1 for s in recent if s["dir"]=="SHORT")
print(f"LONG={lo} SHORT={sh}")

# 按币种
sym_count = Counter(s["sym"].lower() for s in recent)
print(f"\nTop 10 币种:")
for sym, n in sym_count.most_common(10):
    lo2 = sum(1 for s in recent if s["sym"].lower()==sym and s["dir"]=="LONG")
    sh2 = sum(1 for s in recent if s["sym"].lower()==sym and s["dir"]=="SHORT")
    print(f"  {sym}: {n}次 (L={lo2} S={sh2})")

# 加载缓存 - 用索引匹配
with open(CACHE, "r", encoding="utf-8") as f:
    raw = json.load(f)
kcache = {int(k): v for k, v in raw.items()}

# 构建全量信号的时间→索引映射
sigs_lower = [(s["time"], s["sym"].lower(), s["dir"]) for s in sigs]
time_idx = {sigs_lower[i]: i for i in range(len(sigs_lower))}

TP, SL = 4.0, 5.0
tpv, slv = TP/100, SL/100

tp_c = sl_c = hd_c = 0
tp_p = 0.0
win = []; lose = []; hold_p = []

for s in recent:
    key = (s["time"], s["sym"].lower(), s["dir"])
    if key not in time_idx:
        continue
    idx = time_idx[key]
    if idx not in kcache:
        continue
    kl = kcache[idx]
    entry = s["px"]
    d = s["dir"]
    found = False
    for h, l, c in kl:
        if d == "LONG":
            if l <= entry*(1-slv):
                sl_c += 1; tp_p -= SL; lose.append(-SL); found = True; break
            if h >= entry*(1+tpv):
                tp_c += 1; tp_p += TP; win.append(TP); found = True; break
        else:
            if h >= entry*(1+slv):
                sl_c += 1; tp_p -= SL; lose.append(-SL); found = True; break
            if l <= entry*(1-tpv):
                tp_c += 1; tp_p += TP; win.append(TP); found = True; break
    if not found:
        hd_c += 1
        fp = (kl[-1][2]-entry)/entry*100 if d=="LONG" else (entry-kl[-1][2])/entry*100
        tp_p += fp
        hold_p.append(fp)

total = tp_c + sl_c + hd_c
tr = tp_c + sl_c
wr = tp_c/tr*100 if tr>0 else 0

print(f"\n=== 回测: TP={TP}% SL={SL}% 30min强平 ===")
print(f"匹配: {total}/{len(recent)} | 止盈={tp_c} 止损={sl_c} 持有={hd_c}")
if tr > 0:
    print(f"触发率: {tr}/{total}={tr/total*100:.1f}% | 胜率: {wr:.1f}%")
print(f"累计: {tp_p:+.2f}% | 期望: {tp_p/total:+.4f}%/单")
if hold_p:
    print(f"持有平均: {sum(hold_p)/len(hold_p):+.2f}% (正:{sum(1 for p in hold_p if p>0)} 负:{sum(1 for p in hold_p if p<0)})")

# 也跑一下LONG/SHORT分开
for dd in ["LONG", "SHORT"]:
    rc = [s for s in recent if s["dir"]==dd]
    tp = sl = hd = 0
    pp = 0.0
    for s in rc:
        key = (s["time"], s["sym"].lower(), s["dir"])
        if key not in time_idx: continue
        idx = time_idx[key]
        if idx not in kcache: continue
        kl = kcache[idx]
        entry = s["px"]
        found = False
        for hh, ll, c in kl:
            if dd == "LONG":
                if ll <= entry*(1-slv): sl+=1; pp-=SL; found=True; break
                if hh >= entry*(1+tpv): tp+=1; pp+=TP; found=True; break
            else:
                if hh >= entry*(1+slv): sl+=1; pp-=SL; found=True; break
                if ll <= entry*(1-tpv): tp+=1; pp+=TP; found=True; break
        if not found:
            hd += 1
            pp += (kl[-1][2]-entry)/entry*100 if dd=="LONG" else (entry-kl[-1][2])/entry*100
    t = tp+sl+hd
    r = tp+sl
    w = tp/r*100 if r>0 else 0
    print(f"  {dd}: TP={tp} SL={sl} HOLD={hd} 胜率={w:.1f}% 累计={pp:+.2f}%")
