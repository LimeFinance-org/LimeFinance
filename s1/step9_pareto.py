# -*- coding: utf-8 -*-
"""
Step 9: 487 币帕累托搜索——寻找"净利"与"胜率"的权衡前沿。
网格：buffer(死区) × SL(止损) × TP(止盈)。
目标：找出不存在"另一配置两维都更优"的帕累托最优配置，以及兼顾两者的平衡点。
"""
import os
import glob
import numpy as np
import pandas as pd

from common import DATA_RAW, load_kline, add_emas, backtest, save_json

TF = "15m"
MIN_BARS = 350

# 网格：buffer 死区，SL 止损，TP 止盈
BUFFERS = [0.0, 0.005, 0.01]
SLS = [0.02, 0.03, 0.04]
TPS = [0.01, 0.015, 0.02, 0.03]


def load_all():
    coins = []
    for f in sorted(glob.glob(os.path.join(DATA_RAW, TF, "*_15m.csv"))):
        sym = os.path.basename(f).replace("_15m.csv", "")
        try:
            df = add_emas(load_kline(sym, TF))
        except Exception:
            continue
        if len(df) < MIN_BARS:
            continue
        coins.append(df)
    return coins


def main():
    coins = load_all()
    print(f"币数={len(coins)}，网格={len(BUFFERS)}×{len(SLS)}×{len(TPS)}={len(BUFFERS)*len(SLS)*len(TPS)} 配置")
    # 预计算每币条件（不同 buffer）
    conds = {}
    for i, df in enumerate(coins):
        c = df["close"]; e200 = df["ema200"]
        arr = {}
        for b in BUFFERS:
            arr[b] = (c.values > e200.values * (1 + b), c.values < e200.values * (1 - b))
        conds[i] = (df, arr)

    results = []
    cfg_idx = 0
    total = len(BUFFERS) * len(SLS) * len(TPS)
    for b in BUFFERS:
        for sl in SLS:
            for tp in TPS:
                nets, wrs = [], []
                for i, (df, arr) in conds.items():
                    lc, sc = arr[b]
                    st = backtest(df, lc, sc, sl=sl, tp=tp)[1]
                    nets.append(st["net"]); wrs.append(st["winrate"])
                avg_net = round(float(np.mean(nets)), 2)
                avg_wr = round(float(np.mean(wrs)), 1)
                prof = round(sum(1 for n in nets if n > 0) / len(nets) * 100, 1)
                results.append({"buf_pct": b*100, "sl_pct": sl*100, "tp_pct": tp*100,
                                "avg_net": avg_net, "avg_wr": avg_wr, "prof_pct": prof})
                cfg_idx += 1
                if cfg_idx % 6 == 0:
                    print(f"  进度 {cfg_idx}/{total}")

    rdf = pd.DataFrame(results)

    # 帕累托最优：不存在另一配置 avg_net>= 且 avg_wr>= 且至少一个严格 >
    def pareto(df):
        sel = []
        arr = df.reset_index().to_dict("records")
        for x in arr:
            dominated = False
            for y in arr:
                if y["index"] == x["index"]:
                    continue
                if (y["avg_net"] >= x["avg_net"] and y["avg_wr"] >= x["avg_wr"]) and \
                   (y["avg_net"] > x["avg_net"] or y["avg_wr"] > x["avg_wr"]):
                    dominated = True
                    break
            if not dominated:
                sel.append(x)
        return pd.DataFrame(sel)

    par = pareto(rdf)

    print("\n" + "=" * 96)
    print(f"全部 {len(rdf)} 配置：(按净利排序)")
    print("=" * 96)
    print(f"{'配置 buf/SL/TP':<16}{'平均净利%':>10}{'平均胜率%':>10}{'盈利币占比%':>12}")
    for _, r in rdf.sort_values("avg_net", ascending=False).head(12).iterrows():
        print(f"{r['buf_pct']:.0f}%/{r['sl_pct']:.0f}%/{r['tp_pct']:.0f}%{r['avg_net']:>15.1f}"
              f"{r['avg_wr']:>9.1f}{r['prof_pct']:>12.1f}")

    print("\n" + "=" * 96)
    print("帕累托最优前沿（同一配置上无法再两维同时变好）：")
    print("=" * 96)
    print(f"{'配置 buf/SL/TP':<16}{'平均净利%':>10}{'平均胜率%':>10}{'盈利币占比%':>12}")
    for _, r in par.sort_values("avg_net", ascending=False).iterrows():
        tag = ""
        if r["avg_wr"] >= 60 and r["avg_net"] >= 40:
            tag = "  ★ 平衡点(胜率↑且净利尚可)"
        elif r["avg_net"] >= 80:
            tag = "  ·高净利"
        elif r["avg_wr"] >= 65:
            tag = "  ·高胜率"
        print(f"{r['buf_pct']:.0f}%/{r['sl_pct']:.0f}%/{r['tp_pct']:.0f}%{r['avg_net']:>15.1f}"
              f"{r['avg_wr']:>9.1f}{r['prof_pct']:>12.1f}{tag}")

    save_json("step9_pareto_search.json", {
        "n_coins": len(coins), "all": results, "pareto": par.to_dict("records")})
    print("\n[保存] results/step9_pareto_search.json")

if __name__ == "__main__":
    main()