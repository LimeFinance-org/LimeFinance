# -*- coding: utf-8 -*-
"""实盘逻辑回测: 30分钟后不平仓, 只留SL兜底, 拉2小时K线"""
import re, requests, time, json, os
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

FAPI = "https://fapi.binance.com"
LOG = r"c:\Users\baby\Desktop\LimeFinance\v7.1\sever\test\pusher.log"
CACHE = r"c:\Users\baby\Desktop\LimeFinance\v7.1\sever\test\kline_cache_2h.json"

TP = 4.0
SL = 5.0
FETCH_MINUTES = 120  # 拉2小时K线

def parse_signals():
    pat = re.compile(r"\[(.{19})\] >>> .+? (LONG|SHORT) (\S+) @ ([\d.]+)")
    s = []
    with open(LOG, "r", encoding="utf-8") as f:
        for l in f:
            m = pat.search(l)
            if m:
                dt = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
                s.append({"sym": m.group(3), "dir": m.group(2),
                          "px": float(m.group(4)), "t": dt.timestamp()})
    return s

def fetch_one(i, sig):
    t0 = int(sig["t"] * 1000)
    t1 = t0 + FETCH_MINUTES * 60 * 1000
    for _ in range(3):
        try:
            r = requests.get(f"{FAPI}/fapi/v1/klines",
                           params={"symbol": sig["sym"], "interval": "1m",
                                   "startTime": t0, "endTime": t1, "limit": FETCH_MINUTES + 5},
                           timeout=10)
            k = r.json()
            if isinstance(k, list) and len(k) >= 5:
                return i, [(float(x[2]), float(x[3]), float(x[4])) for x in k]
        except:
            time.sleep(1)
    return i, None

def simulate_real(entry, d, kl, tp, sl):
    """前30分钟TP/SL双活, 30分钟后只SL兜底"""
    tpv, slv = tp/100, sl/100
    for i, (h, l, c) in enumerate(kl):
        mins = i + 1
        if mins <= 30:
            # 前30分钟: 双活
            if d == "LONG":
                if l <= entry*(1-slv): return "SL(前30min)", -sl, mins
                if h >= entry*(1+tpv): return "TP", tp, mins
            else:
                if h >= entry*(1+slv): return "SL(前30min)", -sl, mins
                if l <= entry*(1-tpv): return "TP", tp, mins
        else:
            # 30分钟后: 只检查SL
            if d == "LONG":
                if l <= entry*(1-slv): return "SL(后)", -sl, mins
            else:
                if h >= entry*(1+slv): return "SL(后)", -sl, mins
    # K线耗尽, 按最后收盘价
    f = kl[-1][2]
    p = (f-entry)/entry*100 if d=="LONG" else (entry-f)/entry*100
    return "耗尽", p, len(kl)

def main():
    sigs = parse_signals()
    print(f"信号: {len(sigs)} | TP={TP}% SL={SL}% | K线时长: {FETCH_MINUTES}min")

    if os.path.exists(CACHE):
        print("加载缓存...")
        with open(CACHE, "r", encoding="utf-8") as f:
            kd = {int(k): v for k, v in json.load(f).items()}
        if len(kd) < len(sigs) * 0.9:
            print("缓存不完整, 重新拉取...")
            kd = {}
    else:
        kd = {}

    if not kd:
        print(f"拉取 {FETCH_MINUTES}min K线 (20线程, 约5-8分钟)...")
        ok = fail = 0
        with ThreadPoolExecutor(max_workers=20) as ex:
            fs = {ex.submit(fetch_one, i, s): i for i, s in enumerate(sigs)}
            for f in as_completed(fs):
                try:
                    i, kl = f.result()
                    if kl: kd[i] = kl; ok += 1
                    else: fail += 1
                except: fail += 1
                if (ok+fail) % 200 == 0: print(f"  {ok+fail}/{len(sigs)} ok={ok}")
        print(f"完成: ok={ok} fail={fail}")
        with open(CACHE, "w", encoding="utf-8") as f:
            json.dump({str(k): v for k, v in kd.items()}, f)
        print(f"缓存: {os.path.getsize(CACHE)/1024/1024:.1f}MB")

    # 模拟
    print("\n模拟中...")
    stats = {"TP": 0, "SL(前)": 0, "SL(后)": 0, "耗尽": 0}
    profit = 0.0
    details = {"TP": [], "SL(前)": [], "SL(后)": [], "耗尽": []}
    dir_st = {"LONG": {}, "SHORT": {}}

    for i, s in enumerate(sigs):
        if i not in kd: continue
        kl = kd[i]
        et, p, m = simulate_real(s["px"], s["dir"], kl, TP, SL)
        if et == "TP":
            stats["TP"] += 1
            details["TP"].append(p)
        elif et.startswith("SL(前"):
            stats["SL(前)"] += 1
            details["SL(前)"].append(p)
        elif et.startswith("SL(后"):
            stats["SL(后)"] += 1
            details["SL(后)"].append(p)
        else:
            stats["耗尽"] += 1
            details["耗尽"].append(p)
        profit += p

    total = sum(stats.values())
    tr = stats["TP"] + stats["SL(前)"] + stats["SL(后)"]
    wr = stats["TP"] / (stats["TP"] + stats["SL(前)"] + stats["SL(后)"]) * 100 if tr > 0 else 0

    print(f"\n{'='*60}")
    print(f"实盘逻辑: 前30分钟TP/SL双活, 30分钟后只SL=5%兜底")
    print(f"TP={TP}%  SL={SL}%  K线={FETCH_MINUTES}min")
    print(f"{'='*60}")
    print(f"止盈:           {stats['TP']}次")
    print(f"止损(前30min):  {stats['SL(前)']}次")
    print(f"止损(后30min+): {stats['SL(后)']}次")
    print(f"耗尽(K线到底):  {stats['耗尽']}次")
    print(f"总计:            {total}次")
    print(f"触发率: {tr}/{total}={tr/total*100:.1f}%")
    print(f"胜率:   {stats['TP']}/{tr}={wr:.1f}%")
    print(f"累计盈利: {profit:+.2f}%  期望值: {profit/total:+.4f}%/单")

    for k in ["TP", "SL(前)", "SL(后)", "耗尽"]:
        if details[k]:
            print(f"  {k}: 平均{sum(details[k])/len(details[k]):+.2f}% (n={len(details[k])})")

    # 对比: 30分钟强行平仓
    print(f"\n--- 对比: 如果30分钟强制平仓 ---")
    tp30 = sl30 = hold30 = 0
    p30 = 0.0
    for i, s in enumerate(sigs):
        if i not in kd: continue
        kl30 = kd[i][:30]  # 只取前30根
        et, p, _ = simulate_real(s["px"], s["dir"], kl30, TP, SL)
        if et == "TP": tp30 += 1; p30 += p
        elif et.startswith("SL("): sl30 += 1; p30 += p
        else: hold30 += 1; p30 += p
    t30 = tp30 + sl30 + hold30
    tr30 = tp30 + sl30
    wr30 = tp30 / tr30 * 100 if tr30 > 0 else 0
    print(f"止盈={tp30} 止损={sl30} 持有到期={hold30}  胜率={wr30:.1f}%  累计={p30:+.2f}%  期望={p30/t30:+.4f}")

    print(f"\n差距: 实盘逻辑={profit:+.2f}% vs 强制平仓={p30:+.2f}% → 差 {profit-p30:+.2f}%")

if __name__ == "__main__":
    main()
