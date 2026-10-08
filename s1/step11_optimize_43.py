# -*- coding: utf-8 -*-
"""
Step 11: 以 4%/3%（净利最高档）为基线继续优化，walk-forward 防过拟合。
候选围绕 4/3 微调（放宽止损/略调止盈/少量死区），只在训练段选优，样本外验证。
"""
import os
import glob
import numpy as np

from common import DATA_RAW, load_kline, add_emas, backtest, save_json

TF = "15m"
MIN_BARS = 350
TRAIN_RATIO = 0.70

CANDIDATES = [
    dict(name="base 4/3",        sl=0.04, tp=0.030, buf=0.000, align=False),
    dict(name="SL5/TP3",         sl=0.05, tp=0.030, buf=0.000, align=False),
    dict(name="SL5/TP3.5",       sl=0.05, tp=0.035, buf=0.000, align=False),
    dict(name="SL5/TP2.5",       sl=0.05, tp=0.025, buf=0.000, align=False),
    dict(name="SL6/TP3",         sl=0.06, tp=0.030, buf=0.000, align=False),
    dict(name="SL5/TP3+buf0.5",  sl=0.05, tp=0.030, buf=0.005, align=False),
    dict(name="SL4/TP3.5",       sl=0.04, tp=0.035, buf=0.000, align=False),
]


def run_cfg(df, cfg):
    c = df["close"]; e200 = df["ema200"]; e34 = df["ema34"]; e60 = df["ema60"]
    lc = c > e200 * (1 + cfg["buf"])
    sc = c < e200 * (1 - cfg["buf"])
    if cfg["align"]:
        lc = lc & (e34 > e60)
        sc = sc & (e34 < e60)
    return backtest(df, lc, sc, sl=cfg["sl"], tp=cfg["tp"])[1]


def agg(rows):
    nets = [r["net"] for r in rows]; wrs = [r["winrate"] for r in rows]
    return dict(avg_net=round(float(np.mean(nets)), 1),
                avg_wr=round(float(np.mean(wrs)), 1),
                prof_pct=round(sum(1 for n in nets if n > 0) / len(nets) * 100, 1),
                n=len(rows))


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
    print(f"币数={n}，训练前{split}根 / 测试后{len(coins[0])-split}根")

    print("\n== 训练段（前70%） ==")
    print(f"{'候选':<18}{'平均净利%':>10}{'平均胜率%':>10}{'盈利币占比%':>12}")
    train_scores = {}
    for cfg in CANDIDATES:
        a = agg([run_cfg(df.iloc[:split], cfg) for df in coins])
        train_scores[cfg["name"]] = a
        print(f"{cfg['name']:<18}{a['avg_net']:>10.1f}{a['avg_wr']:>9.1f}{a['prof_pct']:>12.1f}")

    best_name = max(train_scores, key=lambda k: train_scores[k]["avg_net"])
    best_cfg = next(c for c in CANDIDATES if c["name"] == best_name)
    print(f"\n>>> 训练段最优：{best_name}（锁定）")

    print("\n== 测试段（后30%，样本外） ==")
    print(f"{'配置':<18}{'平均净利%':>10}{'平均胜率%':>10}{'盈利币占比%':>12}")
    base_cfg = CANDIDATES[0]
    res = {}
    for tag, cfg in [("base 4/3", base_cfg), (f"锁定 {best_name}", best_cfg)]:
        a = agg([run_cfg(df.iloc[split:], cfg) for df in coins])
        res[tag] = a
        print(f"{tag:<18}{a['avg_net']:>10.1f}{a['avg_wr']:>9.1f}{a['prof_pct']:>12.1f}")

    b, sel = res["base 4/3"], res[f"锁定 {best_name}"]
    verdict = ("样本外有效（净利/胜率均不降）" if sel["avg_net"] >= b["avg_net"] and sel["avg_wr"] >= b["avg_wr"]
               else "样本外未超越基线，不建议改")
    print(f"\n>>> 判定：{verdict}")

    save_json("step11_optimize_43.json", {
        "n_coins": n, "split": split, "train_scores": train_scores,
        "locked": best_name, "test": res, "verdict": verdict})
    print("\n[保存] results/step11_optimize_43.json")


if __name__ == "__main__":
    main()