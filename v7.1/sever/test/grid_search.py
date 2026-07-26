# -*- coding: utf-8 -*-
"""TP/SL 网格搜索 - 从 pusher.log 真实信号找出最佳止盈止损组合"""
import re, requests, time, json, os, sys
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

PROGRESS_LOG = r"c:\Users\baby\Desktop\LimeFinance\v7.1\sever\test\progress.log"
def log(msg):
    print(msg, flush=True)
    with open(PROGRESS_LOG, "a", encoding="utf-8") as f:
        f.write(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}\n")

FAPI = "https://fapi.binance.com"
LOG = r"c:\Users\baby\Desktop\LimeFinance\v7.1\sever\test\pusher.log"
CACHE = r"c:\Users\baby\Desktop\LimeFinance\v7.1\sever\test\kline_cache.json"
OUT = r"c:\Users\baby\Desktop\LimeFinance\v7.1\sever\test\grid_results.txt"

# 搜索范围
TP_RANGE = [0.5, 0.8, 1.0, 1.2, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0]
SL_RANGE = [0.5, 0.8, 1.0, 1.2, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0]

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
    t1 = t0 + 30 * 60 * 1000
    for retry in range(5):
        try:
            r = requests.get(f"{FAPI}/fapi/v1/klines",
                           params={"symbol": sig["sym"], "interval": "1m",
                                   "startTime": t0, "endTime": t1, "limit": 35}, timeout=30)
            k = r.json()
            if isinstance(k, list) and len(k) >= 5:
                return i, [(float(x[2]), float(x[3]), float(x[4])) for x in k]
        except Exception as e:
            time.sleep(2 + retry * 2)
    return i, None

def simulate(entry, d, kl, tp, sl):
    """逐根K线模拟, 同根先止损后止盈(保守)"""
    tpv, slv = tp/100, sl/100
    for h, l, c in kl:
        if d == "LONG":
            if l <= entry*(1-slv): return "SL", -sl
            if h >= entry*(1+tpv): return "TP", tp
        else:
            if h >= entry*(1+slv): return "SL", -sl
            if l <= entry*(1-tpv): return "TP", tp
    f = kl[-1][2]
    p = (f-entry)/entry*100 if d=="LONG" else (entry-f)/entry*100
    return "HOLD", p

def main():
    sigs = parse_signals()
    log(f"信号: {len(sigs)}")

    # 加载缓存或重新拉取
    if os.path.exists(CACHE):
        log("加载K线缓存...")
        with open(CACHE, "r", encoding="utf-8") as f:
            kd = json.load(f)
        kd = {int(k): v for k, v in kd.items()}
        log(f"缓存: {len(kd)} 个")
        if len(kd) < len(sigs) * 0.95:
            log("缓存不完整, 重新拉取...")
            kd = {}
    else:
        kd = {}

    if not kd:
        log("拉取K线 (5线程)...")
        ok = fail = 0
        with ThreadPoolExecutor(max_workers=5) as ex:
            fs = {ex.submit(fetch_one, i, s): i for i, s in enumerate(sigs)}
            for f in as_completed(fs):
                try:
                    i, kl = f.result()
                    if kl: kd[i] = kl; ok += 1
                    else: fail += 1
                except: fail += 1
                if (ok+fail) % 200 == 0: log(f"  {ok+fail}/{len(sigs)} ok={ok}")
        log(f"完成: ok={ok} fail={fail}")
        # 保存缓存
        kd_str = {str(k): v for k, v in kd.items()}
        with open(CACHE, "w", encoding="utf-8") as f:
            json.dump(kd_str, f)
        log(f"缓存已保存: {CACHE} ({os.path.getsize(CACHE)/1024/1024:.1f}MB)")

    # 预计算每个信号是否达到各阈值 (避免嵌套循环)
    log("预计算各阈值触发...")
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
    log(f"\n网格搜索: TP={TP_RANGE} SL={SL_RANGE}")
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

    # 输出
    lines = [f"=== 网格搜索结果 ===",
             f"信号: {len(sigs)} | K线数据: {len(kd)} 个",
             f"TP范围: {TP_RANGE}", f"SL范围: {SL_RANGE}", "",
             f"=== Top 10 最佳组合 (按期望值%/单) ==="]
    for r in sorted(results, key=lambda x: -x[7])[:10]:
        tp, sl, t, s, h, wr, cum, ev = r
        lines.append(f"  TP={tp:.1f}%  SL={sl:.1f}%  |  TP={t} SL={s} HOLD={h}  胜率={wr:.1f}%  累计={cum:+.2f}%  期望={ev:+.4f}%/单")

    lines.append("")
    lines.append("=== 完整矩阵 (期望值%/单) ===")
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
    lines.append("=== 完整矩阵 (累计盈利%) ===")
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
    log("\n" + result)
    with open(OUT, "w", encoding="utf-8") as f:
        f.write(result)
    log(f"\n结果已保存: {OUT}")

if __name__ == "__main__":
    main()
