"""Full Grid Search - all 2480 signals"""
import re, requests, time, json, os, sys
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

FAPI = "https://fapi.binance.com"
LOG = r"c:\Users\baby\Desktop\LimeFinance\v7.1\sever\test\pusher.log"
CACHE = r"c:\Users\baby\Desktop\LimeFinance\v7.1\sever\test\kline_cache.json"
OUT = r"c:\Users\baby\Desktop\LimeFinance\v7.1\sever\test\grid_results.txt"

TP_RANGE = [0.5, 0.8, 1.0, 1.2, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0]
SL_RANGE = [0.5, 0.8, 1.0, 1.2, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0]

# 解析信号
pat = re.compile(r"\[(.{19})\] >>> .+? (LONG|SHORT) (\S+) @ ([\d.]+)")
sigs = []
with open(LOG, "r", encoding="utf-8") as f:
    for l in f:
        m = pat.search(l)
        if m:
            dt = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            sigs.append({"sym": m.group(3), "dir": m.group(2),
                      "px": float(m.group(4)), "t": dt.timestamp()})
print(f"Total signals: {len(sigs)}", flush=True)

# 加载缓存
kd = {}
need_fetch = True
if os.path.exists(CACHE):
    print(f"Loading cache...", flush=True)
    with open(CACHE, "r", encoding="utf-8") as f:
        kd_raw = json.load(f)
    kd = {int(k): v for k, v in kd_raw.items()}
    print(f"Loaded {len(kd)} cached klines", flush=True)
    if len(kd) >= len(sigs) * 0.9:
        need_fetch = False
        print("Cache sufficient, skipping fetch", flush=True)

def fetch_one(i, sig):
    t0 = int(sig["t"] * 1000)
    t1 = t0 + 30 * 60 * 1000
    for retry in range(3):
        try:
            r = requests.get(f"{FAPI}/fapi/v1/klines",
                           params={"symbol": sig["sym"], "interval": "1m",
                                   "startTime": t0, "endTime": t1, "limit": 35}, timeout=15)
            if r.status_code != 200:
                return i, None
            k = r.json()
            if isinstance(k, list) and len(k) >= 5:
                return i, [(float(x[2]), float(x[3]), float(x[4])) for x in k]
        except:
            time.sleep(1 + retry)
    return i, None

if need_fetch:
    kd = {}
    ok = fail = 0
    print("Fetching K-lines (5 threads)...", flush=True)
    with ThreadPoolExecutor(max_workers=5) as ex:
        fs = {ex.submit(fetch_one, i, s): i for i, s in enumerate(sigs)}
        for f in as_completed(fs):
            try:
                i, kl = f.result()
                if kl:
                    kd[i] = kl
                    ok += 1
                else:
                    fail += 1
            except:
                fail += 1
            total = ok + fail
            if total % 200 == 0:
                print(f"  {total}/{len(sigs)} ok={ok} fail={fail}", flush=True)
    print(f"Fetch done: ok={ok} fail={fail}", flush=True)
    # 保存缓存
    kd_str = {str(k): v for k, v in kd.items()}
    with open(CACHE, "w", encoding="utf-8") as f:
        json.dump(kd_str, f)
    print(f"Cache saved ({os.path.getsize(CACHE)/1024/1024:.1f}MB)", flush=True)

print(f"K-line data for {len(kd)} signals", flush=True)

# 预计算
print("Precomputing gains/losses...", flush=True)
gains = {}
losses = {}
for i, s in enumerate(sigs):
    if i not in kd: continue
    kl = kd[i]
    if s["dir"] == "LONG":
        g = [(h - s["px"])/s["px"]*100 for h, l, c in kl]
        ls = [(l - s["px"])/s["px"]*100 for h, l, c in kl]
    else:
        g = [(s["px"] - l)/s["px"]*100 for h, l, c in kl]
        ls = [(s["px"] - h)/s["px"]*100 for h, l, c in kl]
    gains[i] = g
    losses[i] = ls

# 网格搜索
print(f"\nGrid search: TP={TP_RANGE} SL={SL_RANGE}", flush=True)
results = []
best = None
best_ev = -999

for tp in TP_RANGE:
    for sl in SL_RANGE:
        tp_c = sl_c = hd_c = 0
        total_p = 0.0
        for i, s in enumerate(sigs):
            if i not in kd: continue
            g = gains[i]
            ls = losses[i]
            triggered = False
            for j in range(len(g)):
                if ls[j] <= -sl:
                    sl_c += 1
                    total_p -= sl
                    triggered = True
                    break
                if g[j] >= tp:
                    tp_c += 1
                    total_p += tp
                    triggered = True
                    break
            if not triggered:
                hd_c += 1
                f = kd[i][-1][2]
                p = (f-s["px"])/s["px"]*100 if s["dir"]=="LONG" else (s["px"]-f)/s["px"]*100
                total_p += p
        tot = tp_c + sl_c + hd_c
        tr = tp_c + sl_c
        wr = tp_c / tr * 100 if tr > 0 else 0
        ev = total_p / tot if tot > 0 else 0
        results.append((tp, sl, tp_c, sl_c, hd_c, wr, total_p, ev))
        if ev > best_ev:
            best_ev = ev
            best = (tp, sl, tp_c, sl_c, hd_c, wr, total_p, ev)

print("Search complete!", flush=True)

# 输出
lines = ["=== Grid Search Results ===",
         f"Signals: {len(sigs)} | K-line data: {len(kd)}",
         f"TP range: {TP_RANGE}", f"SL range: {SL_RANGE}", "",
         "=== Top 10 (by EV%/trade) ==="]
for r in sorted(results, key=lambda x: -x[7])[:10]:
    tp, sl, t, s, h, wr, cum, ev = r
    lines.append(f"  TP={tp:.1f}%  SL={sl:.1f}%  |  TP={t} SL={s} HOLD={h}  WR={wr:.1f}%  Cum={cum:+.2f}%  EV={ev:+.4f}%/trade")

lines.append("")
lines.append("=== Matrix (EV%/trade) ===")
header = "TP\\SL  " + "".join(f"{x:>7.1f}%" for x in SL_RANGE)
lines.append(header)
lines.append("-" * len(header))
for tp in TP_RANGE:
    row = f"  {tp:4.1f}%  "
    for sl in SL_RANGE:
        for r in results:
            if r[0] == tp and r[1] == sl:
                row += f"{r[7]:+7.3f}"
                break
        else:
            row += "       "
    lines.append(row)

lines.append("")
lines.append("=== Matrix (Cumulative PnL%) ===")
header2 = "TP\\SL  " + "".join(f"{x:>9.1f}%" for x in SL_RANGE)
lines.append(header2)
lines.append("-" * len(header2))
for tp in TP_RANGE:
    row = f"  {tp:4.1f}%  "
    for sl in SL_RANGE:
        for r in results:
            if r[0] == tp and r[1] == sl:
                row += f"{r[6]:+9.1f}"
                break
        else:
            row += "         "
    lines.append(row)

result = "\n".join(lines)
print("\n" + result, flush=True)
with open(OUT, "w", encoding="utf-8") as f:
    f.write(result)
print(f"\nResults saved to: {OUT}", flush=True)
