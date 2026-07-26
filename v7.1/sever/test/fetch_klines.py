"""只拉取K线数据并缓存"""
import re, requests, time, json, os, sys
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

FAPI = "https://fapi.binance.com"
LOG = r"c:\Users\baby\Desktop\LimeFinance\v7.1\sever\test\pusher.log"
CACHE = r"c:\Users\baby\Desktop\LimeFinance\v7.1\sever\test\kline_cache.json"
FLUSH_EVERY = 200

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

kd = {}
failed = set()
ok = fail = 0

print(f"Fetching with 5 threads...", flush=True)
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
                failed.add(sigs[i]["sym"])
        except:
            fail += 1
        total = ok + fail
        if total % FLUSH_EVERY == 0:
            print(f"  {total}/{len(sigs)} ok={ok} fail={fail}", flush=True)
            # 渐进保存
            kd_str = {str(k): v for k, v in kd.items()}
            with open(CACHE, "w", encoding="utf-8") as f:
                json.dump(kd_str, f)

print(f"Done: ok={ok} fail={fail}", flush=True)
print(f"Failed symbols: {sorted(failed)}", flush=True)

# 最终保存
kd_str = {str(k): v for k, v in kd.items()}
with open(CACHE, "w", encoding="utf-8") as f:
    json.dump(kd_str, f)
print(f"Cache saved: {CACHE} ({os.path.getsize(CACHE)/1024/1024:.1f}MB)", flush=True)
