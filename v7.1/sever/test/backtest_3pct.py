# -*- coding: utf-8 -*-
"""3%/3% 回测"""
import re, requests, time
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

FAPI = "https://fapi.binance.com"
LOG = r"c:\Users\baby\Desktop\LimeFinance\v7.1\sever\test\pusher.log"
OUT = r"c:\Users\baby\Desktop\LimeFinance\v7.1\sever\test\backtest_3pct.txt"

def parse():
    pat = re.compile(r"\[(.{19})\] >>> .+? (LONG|SHORT) (\S+) @ ([\d.]+)")
    s = []
    with open(LOG, "r", encoding="utf-8") as f:
        for l in f:
            m = pat.search(l)
            if m:
                dt = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
                s.append({"sym": m.group(3), "dir": m.group(2), "px": float(m.group(4)), "t": dt.timestamp()})
    return s

def fetch(sym, t0):
    t1 = t0 + 30 * 60 * 1000
    for _ in range(3):
        try:
            r = requests.get(f"{FAPI}/fapi/v1/klines", params={"symbol": sym, "interval": "1m", "startTime": t0, "endTime": t1, "limit": 35}, timeout=10)
            k = r.json()
            if isinstance(k, list) and len(k) >= 5: return k
        except: time.sleep(1)
    return None

def sim(entry, d, kl, tp=3.0, sl=3.0):
    tpv, slv = tp/100, sl/100
    for i, k in enumerate(kl):
        h, l = float(k[2]), float(k[3])
        if d == "LONG":
            if l <= entry*(1-slv): return "SL", -sl, i+1
            if h >= entry*(1+tpv): return "TP", tp, i+1
        else:
            if h >= entry*(1+slv): return "SL", -sl, i+1
            if l <= entry*(1-tpv): return "TP", tp, i+1
    f = float(kl[-1][4])
    p = (f-entry)/entry*100 if d=="LONG" else (entry-f)/entry*100
    return "HOLD", p, len(kl)

def main():
    sigs = parse()
    print(f"信号: {len(sigs)}")
    print("拉K线...")
    kd = {}
    ok = fail = 0
    def one(i, s):
        return i, fetch(s["sym"], int(s["t"]*1000))
    with ThreadPoolExecutor(max_workers=20) as ex:
        fs = {ex.submit(one, i, s): i for i, s in enumerate(sigs)}
        for f in as_completed(fs):
            try:
                i, kl = f.result()
                if kl: kd[i] = kl; ok += 1
                else: fail += 1
            except: fail += 1
            if (ok+fail) % 200 == 0: print(f"  {ok+fail}/{len(sigs)}")
    print(f"ok={ok} fail={fail}")

    lines = [f"信号: {len(sigs)} | K线ok={ok} fail={fail}", f"策略: TP=3% SL=3%", ""]
    tp=sl=hd=0; tp_p=0; hp=[]
    st = {"LONG":{"t":0,"s":0,"h":0,"p":0},"SHORT":{"t":0,"s":0,"h":0,"p":0}}
    for i, s in enumerate(sigs):
        if i not in kd: continue
        et, p, m = sim(s["px"], s["dir"], kd[i])
        tp += et=="TP"; sl += et=="SL"; hd += et=="HOLD"
        tp_p += p
        if et=="HOLD": hp.append(p)
        st[s["dir"]]["t"] += et=="TP"; st[s["dir"]]["s"] += et=="SL"
        st[s["dir"]]["h"] += et=="HOLD"; st[s["dir"]]["p"] += p

    tot = tp+sl+hd; tr = tp+sl
    wr = tp/tr*100 if tr else 0
    lines.append(f"止盈={tp} 止损={sl} 持有={hd} 总={tot}")
    lines.append(f"触发率={tr}/{tot}={tr/tot*100:.1f}% 胜率={wr:.1f}%")
    lines.append(f"累计={tp_p:+.2f}% 期望={tp_p/tot:+.4f}%/单")
    if hp: lines.append(f"持有平均={sum(hp)/len(hp):+.2f}%")
    lines.append("")
    for d in ["LONG","SHORT"]:
        x=st[d]; t=x["t"]+x["s"]+x["h"]; r=x["t"]+x["s"]
        w=x["t"]/r*100 if r else 0
        lines.append(f"{d}: TP={x['t']} SL={x['s']} HOLD={x['h']} 胜率={w:.1f}% 累计={x['p']:+.2f}%")

    res = "\n".join(lines)
    print("\n"+res)
    with open(OUT, "w", encoding="utf-8") as f: f.write(res)
    print(f"\n保存: {OUT}")

if __name__ == "__main__":
    main()
