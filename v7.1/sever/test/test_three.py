# -*- coding: utf-8 -*-
"""三个组合专项回测: 3/5, 4/5, 4/6"""
import json, os
from collections import defaultdict

CACHE = r"c:\Users\baby\Desktop\LimeFinance\v7.1\sever\test\kline_cache.json"
import re
from datetime import datetime

LOG = r"c:\Users\baby\Desktop\LimeFinance\v7.1\sever\test\pusher.log"
pat = re.compile(r"\[(.{19})\] >>> .+? (LONG|SHORT) (\S+) @ ([\d.]+)")
sigs = []
with open(LOG, "r", encoding="utf-8") as f:
    for l in f:
        m = pat.search(l)
        if m:
            dt = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            sigs.append({"sym": m.group(3), "dir": m.group(2),
                         "px": float(m.group(4)), "t": dt.timestamp()})

with open(CACHE, "r", encoding="utf-8") as f:
    kd_raw = json.load(f)
kd = {int(k): v for k, v in kd_raw.items()}
print(f"信号: {len(sigs)} | K线: {len(kd)}")

COMBOS = [(3.0, 5.0), (4.0, 5.0), (4.0, 6.0)]

def simulate(entry, d, kl, tp, sl):
    tpv, slv = tp/100, sl/100
    for i, (h, l, c) in enumerate(kl):
        if d == "LONG":
            if l <= entry*(1-slv): return "SL", -sl, i+1
            if h >= entry*(1+tpv): return "TP", tp, i+1
        else:
            if h >= entry*(1+slv): return "SL", -sl, i+1
            if l <= entry*(1-tpv): return "TP", tp, i+1
    f = kl[-1][2]
    p = (f-entry)/entry*100 if d=="LONG" else (entry-f)/entry*100
    return "HOLD", p, len(kl)

for tp, sl in COMBOS:
    print(f"\n{'='*70}")
    print(f"TP={tp}%  SL={sl}%")
    print(f"{'='*70}")
    
    stats = {"TP": 0, "SL": 0, "HOLD": 0, "profit": 0.0}
    dir_stats = {"LONG": {"TP": 0, "SL": 0, "HOLD": 0, "profit": 0.0, "n": 0},
                 "SHORT": {"TP": 0, "SL": 0, "HOLD": 0, "profit": 0.0, "n": 0}}
    hold_profits = []
    tp_profits = []
    sl_profits = []
    tp_mins = []
    sl_mins = []
    
    for i, s in enumerate(sigs):
        if i not in kd: continue
        et, p, m = simulate(s["px"], s["dir"], kd[i], tp, sl)
        stats[et] += 1
        stats["profit"] += p
        
        d = s["dir"]
        dir_stats[d][et] += 1
        dir_stats[d]["profit"] += p
        dir_stats[d]["n"] += 1
        
        if et == "TP":
            tp_profits.append(p)
            tp_mins.append(m)
        elif et == "SL":
            sl_profits.append(p)
            sl_mins.append(m)
        else:
            hold_profits.append(p)
    
    total = stats["TP"] + stats["SL"] + stats["HOLD"]
    tr = stats["TP"] + stats["SL"]
    wr = stats["TP"] / tr * 100 if tr > 0 else 0
    
    print(f"  止盈: {stats['TP']}次 | 止损: {stats['SL']}次 | 持有到期: {stats['HOLD']}次")
    print(f"  触发率: {tr}/{total}={tr/total*100:.1f}%  胜率(触发内): {stats['TP']}/{tr}={wr:.1f}%")
    print(f"  胜率(总): {stats['TP']}/{total}={stats['TP']/total*100:.1f}%")
    print(f"  累计盈利: {stats['profit']:+.2f}%  期望值: {stats['profit']/total:+.4f}%/单")
    
    if tp_mins: print(f"  止盈平均耗时: {sum(tp_mins)/len(tp_mins):.1f}min (最快{min(tp_mins)}min 最慢{max(tp_mins)}min)")
    if sl_mins: print(f"  止损平均耗时: {sum(sl_mins)/len(sl_mins):.1f}min (最快{min(sl_mins)}min 最慢{max(sl_mins)}min)")
    if hold_profits: print(f"  持有到期平均: {sum(hold_profits)/len(hold_profits):+.2f}% (正: {sum(1 for p in hold_profits if p>0)} 负: {sum(1 for p in hold_profits if p<0)})")
    
    print(f"\n  LONG (n={dir_stats['LONG']['n']}): TP={dir_stats['LONG']['TP']} SL={dir_stats['LONG']['SL']} HOLD={dir_stats['LONG']['HOLD']} 胜率={dir_stats['LONG']['TP']/(dir_stats['LONG']['TP']+dir_stats['LONG']['SL'])*100 if dir_stats['LONG']['TP']+dir_stats['LONG']['SL']>0 else 0:.1f}% 累计={dir_stats['LONG']['profit']:+.2f}%")
    print(f"  SHORT(n={dir_stats['SHORT']['n']}): TP={dir_stats['SHORT']['TP']} SL={dir_stats['SHORT']['SL']} HOLD={dir_stats['SHORT']['HOLD']} 胜率={dir_stats['SHORT']['TP']/(dir_stats['SHORT']['TP']+dir_stats['SHORT']['SL'])*100 if dir_stats['SHORT']['TP']+dir_stats['SHORT']['SL']>0 else 0:.1f}% 累计={dir_stats['SHORT']['profit']:+.2f}%")
    
    # 盈亏比
    avg_tp = sum(tp_profits)/len(tp_profits) if tp_profits else 0
    avg_sl = abs(sum(sl_profits)/len(sl_profits)) if sl_profits else 0
    print(f"  平均止盈: +{avg_tp:.2f}% | 平均止损: -{avg_sl:.2f}% | 盈亏比: 1:{avg_sl/avg_tp:.1f}" if avg_tp > 0 else f"  盈亏比: N/A")
