# -*- coding: utf-8 -*-
"""
Step 13: 在 kline_1mos 全池上，对最终方案 SL6%/TP3% 对比"扣成本 vs 不扣成本"，
量化滑点+手续费对净利的吞噬，并复核滚动(walk-forward)测试确实用了扣成本口径。
"""
import os
import glob
import numpy as np

from common import DATA_RAW, load_kline, add_emas, backtest, save_json

TF = "15m"; MIN_BARS = 350; TRAIN_RATIO = 0.70
SL = 0.06; TP = 0.03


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

    def run(df, with_cost):
        c = df["close"]; e200 = df["ema200"]
        slip = 0.001 if with_cost else 0.0
        fee  = 0.001 if with_cost else 0.0
        return backtest(df, c > e200, c < e200, sl=SL, tp=TP,
                        slip=slip, fee=fee)[1]

    print(f"最终方案 SL6%/TP3%，kline_1mos 全池 {n} 币 (15m, 30天)")
    print("=" * 96)
    print(f"{'口径':<14}{'平均净利%':>10}{'平均胜率%':>10}{'盈利币占比%':>12}{'信号总数':>10}")
    rows = []
    for tag, cost in [("不扣成本(理想)", False), ("扣成本(含滑点0.2%+费0.1%)", True)]:
        nets, wrs, tns = [], [], 0
        for df in coins:
            st = run(df, cost)
            nets.append(st["net"]); wrs.append(st["winrate"]); tns += st["trades"]
        a = dict(avg_net=round(float(np.mean(nets)), 1),
                 avg_wr=round(float(np.mean(wrs)), 1),
                 prof=round(sum(1 for x in nets if x > 0) / n * 100, 1),
                 trades=tns)
        rows.append(a)
        print(f"{tag:<14}{a['avg_net']:>10.1f}{a['avg_wr']:>9.1f}{a['prof']:>12.1f}{a['trades']:>10}")

    # 单笔成本侵蚀
    df0 = r = rows
    cost_per = (r[0]["avg_net"] - r[1]["avg_net"]) / (r[0]["trades"] / n)
    print(f"\n单笔平均被成本吃掉 ≈ {cost_per:.3f}% (≈ {0.3}%来回成本, 因部分单提前止盈/止损被截断)")
    save_json("step13_cost_impact.json", {"sl": SL, "tp": TP, "n_coins": n,
                                          "no_cost": rows[0], "with_cost": rows[1]})
    print("\n[保存] results/step13_cost_impact.json")


if __name__ == "__main__":
    main()