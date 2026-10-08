# -*- coding: utf-8 -*-
"""
Step 10: 继续优化的 walk-forward（前推样本外）验证，严格防过拟合。
方法：
  1) 每币 30 天切分：前 70% 训练 / 后 30% 测试（样本外）。
  2) 仅用很小的候选集（7 个，避免挖参数）在训练段选优。
  3) 锁定参数后在测试段（模型未见过）验证：只有样本外也变好才算有效优化。
评价：平均净利、平均胜率、盈利币占比。
"""
import os
import glob
import numpy as np
import pandas as pd

from common import DATA_RAW, load_kline, add_emas, backtest, save_json

TF = "15m"
MIN_BARS = 350
TRAIN_RATIO = 0.70

# 候选集（小，围绕现状微调，避免过度挖掘）
CANDIDATES = [
    dict(name="base 4/2",        sl=0.04, tp=0.02, buf=0.000, align=False),
    dict(name="+buf0.5%",        sl=0.04, tp=0.02, buf=0.005, align=False),
    dict(name="+buf1%",          sl=0.04, tp=0.02, buf=0.010, align=False),
    dict(name="+align",          sl=0.04, tp=0.02, buf=0.000, align=True),
    dict(name="SL5/TP2",         sl=0.05, tp=0.02, buf=0.000, align=False),
    dict(name="SL5/TP2+buf0.5",  sl=0.05, tp=0.02, buf=0.005, align=False),
    dict(name="4/2+buf0.5+align",sl=0.04, tp=0.02, buf=0.005, align=True),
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
                n_coins=len(rows))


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
    n = len(coins)
    split = int(len(coins[0]) * TRAIN_RATIO)
    print(f"币数={n}，每币bar={len(coins[0])}，训练前{split}根 / 测试后{len(coins[0])-split}根")

    # —— 训练段选优 ——
    print("\n== 训练段（前70%）各候选表现 ==")
    print(f"{'候选':<18}{'平均净利%':>10}{'平均胜率%':>10}{'盈利币占比%':>12}")
    train_scores = {}
    for cfg in CANDIDATES:
        rows = [run_cfg(df.iloc[:split], cfg) for df in coins]
        a = agg(rows)
        train_scores[cfg["name"]] = a
        print(f"{cfg['name']:<18}{a['avg_net']:>10.1f}{a['avg_wr']:>9.1f}{a['prof_pct']:>12.1f}")

    # 选训练段净利最高者锁定
    best_name = max(train_scores, key=lambda k: train_scores[k]["avg_net"])
    best_cfg = next(c for c in CANDIDATES if c["name"] == best_name)
    print(f"\n>>> 训练段最优：{best_name}（锁定参数）")

    # —— 测试段（样本外）验证 ——
    print("\n== 测试段（后30%，样本外）验证 ==")
    print(f"{'配置':<18}{'平均净利%':>10}{'平均胜率%':>10}{'盈利币占比%':>12}")
    base_cfg = CANDIDATES[0]
    res = {}
    for tag, cfg in [("base 4/2", base_cfg), (f"锁定 {best_name}", best_cfg)]:
        rows = [run_cfg(df.iloc[split:], cfg) for df in coins]
        a = agg(rows)
        res[tag] = a
        print(f"{tag:<18}{a['avg_net']:>10.1f}{a['avg_wr']:>9.1f}{a['prof_pct']:>12.1f}")

    b, sel = res["base 4/2"], res[f"锁定 {best_name}"]
    verdict = ("样本外有效（净利/胜率均不降）" if sel["avg_net"] >= b["avg_net"] and sel["avg_wr"] >= b["avg_wr"]
               else "样本外未超越基线（可能过拟合，不建议改）")
    print(f"\n>>> 判定：{verdict}")

    save_json("step10_walkforward.json", {
        "n_coins": n, "split": int(split), "train_scores": train_scores,
        "locked": best_name, "test": res, "verdict": verdict})
    print("\n[保存] results/step10_walkforward.json")


if __name__ == "__main__":
    main()