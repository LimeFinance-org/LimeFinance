# -*- coding: utf-8 -*-
"""
Step 12: 止损宽度敏感性扫描——判断"放宽止损就变好"是真 edge 还是牛市泡沫。
对 SL ∈ {3,4,5,6,7,8}% × TP3% 在 487 币全池(walk-forward)上对比。
若 SL 越宽净利单调上升 → 高度怀疑过拟合单边行情；若见顶回落 → 存在真实拐点。
"""
import os
import glob
import numpy as np

from common import DATA_RAW, load_kline, add_emas, backtest, save_json

TF = "15m"; MIN_BARS = 350; TRAIN_RATIO = 0.70
SLS = [0.03, 0.04, 0.05, 0.06, 0.07, 0.08]
TP = 0.03


def run_cfg(df, sl):
    c = df["close"]; e200 = df["ema200"]
    return backtest(df, c > e200, c < e200, sl=sl, tp=TP)[1]


def agg(rows, n):
    return dict(avg_net=round(float(np.mean([r["net"] for r in rows])), 1),
                avg_wr=round(float(np.mean([r["winrate"] for r in rows])), 1),
                prof_pct=round(sum(1 for r in rows if r["net"] > 0) / n * 100, 1))


def main():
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
    n = len(coins); split = int(len(coins[0]) * TRAIN_RATIO)

    print("== 止损宽度扫描（TP=3%，487币） ==")
    print(f"{'SL':>6}{'训练净利%':>10}{'训练胜率%':>10}{'测试净利%':>10}{'测试胜率%':>9}{'测试盈利币%':>11}")
    rows_out = []
    train_trend, test_trend = [], []
    for sl in SLS:
        tr = agg([run_cfg(df.iloc[:split], sl) for df in coins], n)
        te = agg([run_cfg(df.iloc[split:], sl) for df in coins], n)
        train_trend.append(tr["avg_net"]); test_trend.append(te["avg_net"])
        print(f"{sl*100:>5.0f}%{tr['avg_net']:>10.1f}{tr['avg_wr']:>9.1f}"
              f"{te['avg_net']:>10.1f}{te['avg_wr']:>9.1f}{te['prof_pct']:>11.1f}")
        rows_out.append(dict(sl=sl*100, train_net=tr["avg_net"], train_wr=tr["avg_wr"],
                             test_net=te["avg_net"], test_wr=te["avg_wr"], test_prof=te["prof_pct"]))

    # 判断趋势
    t = test_trend
    peak = t.index(max(t))
    if t[-1] > t[0] and all(t[i] <= t[i+1] + 3 for i in range(len(t)-1)):
        trend = "测试段净利随SL单调上升 → 疑似牛市泡沫/过拟合，拐点未现"
    elif max(t) > t[-1]:
        trend = f"测试段在 SL={SLS[peak]*100:.0f}% 见顶后回落 → 存在真实拐点"
    else:
        trend = "趋势不明"
    print(f"\n>>> 判定：{trend}")

    save_json("step12_sl_sweep.json", {"sls": rows_out, "trend": trend})
    print("\n[保存] results/step12_sl_sweep.json")


if __name__ == "__main__":
    main()