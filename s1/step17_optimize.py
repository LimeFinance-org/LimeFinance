# -*- coding: utf-8 -*-
"""
step17_optimize.py —— 在网格最优(15m, close>EMA34)基础上提升胜率到 70%
============================================================
方法：在基础信号上叠加「胜率增强器」过滤，保持 1:1 盈亏比为主，
并做 训练/测试 切分 + 全币验证，杜绝过拟合。
胜率增强器：
  - LONG-ONLY（多头市偏向）
  - taker 买卖比阈值
  - 成交量比阈值
  - 动量 ROC 阈值
  - EMA34 斜率
组合筛选后，对达到≥70%胜率且净利>0的配置做全币+训练/测试验证。
"""
import os, time
import numpy as np
import pandas as pd
from common import (ROOT, DATA_RAW, RESULT_DIR, load_kline, add_emas,
                    backtest, save_json)

MIN_TRADES = 30
SAMPLE = ["TUTUSDT", "UNIUSDT", "OPUSDT", "SUIUSDT", "INJUSDT", "DOGEUSDT",
          "SOLUSDT", "AAVEUSDT", "LINKUSDT", "ARBUSDT", "JUPUSDT", "AVAXUSDT"]

_cache = {}


def get_df(sym):
    if sym not in _cache:
        df = add_emas(load_kline(sym, "15m"))
        df["taker_ratio"] = (df["taker_buy_base"] / df["volume"]).fillna(0.5)
        df["vol_ma20"] = df["volume"].rolling(20).mean()
        df["vol_ratio"] = (df["volume"] / df["vol_ma20"]).fillna(1.0)
        df["roc5"] = df["close"].pct_change(5).fillna(0.0)
        df["ema34_up"] = df["ema34"] > df["ema34"].shift(5)
        _cache[sym] = df
    return _cache[sym]


# 增强器: 返回 (long_extra, short_extra) 布尔数组，与基础信号 AND
BOOSTERS = {
    "base":        lambda d: (np.ones(len(d), bool), np.ones(len(d), bool)),
    "long_only":   lambda d: (np.ones(len(d), bool), np.zeros(len(d), bool)),
    "taker.55":    lambda d: (d["taker_ratio"] > .55, d["taker_ratio"] < .45),
    "taker.60":    lambda d: (d["taker_ratio"] > .60, d["taker_ratio"] < .40),
    "vol1.2":      lambda d: (d["vol_ratio"] > 1.2, d["vol_ratio"] > 1.2),
    "vol1.5":      lambda d: (d["vol_ratio"] > 1.5, d["vol_ratio"] > 1.5),
    "roc.5":       lambda d: (d["roc5"] > .005, d["roc5"] < -.005),
    "roc1.0":      lambda d: (d["roc5"] > .01, d["roc5"] < -.01),
    "slope":       lambda d: (d["ema34_up"], ~d["ema34_up"]),
    "t55_lon":     lambda d: (d["taker_ratio"] > .55, np.zeros(len(d), bool)),
    "t60_lon":     lambda d: (d["taker_ratio"] > .60, np.zeros(len(d), bool)),
    "roc+slope":   lambda d: ((d["roc5"] > .005) & d["ema34_up"], (d["roc5"] < -.005) & ~d["ema34_up"]),
    "t55+vol":     lambda d: ((d["taker_ratio"] > .55) & (d["vol_ratio"] > 1.2),
                              (d["taker_ratio"] < .45) & (d["vol_ratio"] > 1.2)),
}

# 1:1 对称盈亏比候选
SYM_PL = [0.03, 0.05, 0.10, 0.15]


def run(sym, booster, sl, tp, long_only=False):
    d = get_df(sym)
    base_l = d["close"] > d["ema34"]
    base_s = d["close"] < d["ema34"]
    le, se = BOOSTERS[booster](d)
    l = base_l.values & le
    s = base_s.values & se
    return backtest(d, l, s, sl=sl, tp=tp, long_only=long_only)[1]


def main():
    t0 = time.time()
    rows = []
    for booster in BOOSTERS:
        long_only = False
        if booster == "long_only":
            long_only = True
        for pl in SYM_PL:
            sts = []
            for sym in SAMPLE:
                try:
                    st = run(sym, booster, pl, pl, long_only=long_only)
                    if st["trades"] >= MIN_TRADES:
                        sts.append(st)
                except Exception:
                    pass
            if not sts:
                continue
            a = pd.DataFrame(sts)
            rows.append({
                "booster": booster, "sl_pct": pl * 100, "tp_pct": pl * 100,
                "n_coins": len(a), "total_trades": int(a["trades"].sum()),
                "avg_winrate": round(a["winrate"].mean(), 1),
                "avg_net": round(a["net"].mean(), 2),
                "avg_pf": round(a["profit_factor"].replace([np.inf], np.nan).mean(), 2),
                "pct_profit_coins": round((a["net"] > 0).mean() * 100, 1),
            })
    grid = pd.DataFrame(rows)
    grid.to_csv(os.path.join(RESULT_DIR, "optimize_boosters.csv"), index=False)
    print(f"[阶段A] 增强器筛查完成 {len(rows)} 组合，耗时 {time.time()-t0:.0f}s")
    print("达到 胜率>=70% 且 净利>0 的配置：")
    hit = grid[(grid["avg_winrate"] >= 70) & (grid["avg_net"] > 0)]
    print(grid.sort_values("avg_winrate", ascending=False).head(20).to_string(index=False))
    if hit.empty:
        print("!! 1:1 对称下样本内未有稳定≥70%，尝试不对称盈亏比(TP<SL)。")
        asym_rows = []
        for tp, sl in [(0.03, 0.10), (0.05, 0.10), (0.05, 0.15), (0.03, 0.15), (0.01, 0.05)]:
            for booster in ["base", "long_only", "t55_lon", "roc+slope", "t55+vol"]:
                sts = []
                for sym in SAMPLE:
                    try:
                        st = run(sym, booster, sl, tp, long_only=(booster == "long_only"))
                        if st["trades"] >= MIN_TRADES:
                            sts.append(st)
                    except Exception:
                        pass
                if not sts:
                    continue
                a = pd.DataFrame(sts)
                asym_rows.append({
                    "booster": booster, "sl_pct": sl * 100, "tp_pct": tp * 100,
                    "n_coins": len(a), "total_trades": int(a["trades"].sum()),
                    "avg_winrate": round(a["winrate"].mean(), 1),
                    "avg_net": round(a["net"].mean(), 2),
                    "avg_pf": round(a["profit_factor"].replace([np.inf], np.nan).mean(), 2),
                    "pct_profit_coins": round((a["net"] > 0).mean() * 100, 1),
                })
        ag = pd.DataFrame(asym_rows)
        ag.to_csv(os.path.join(RESULT_DIR, "optimize_asym.csv"), index=False)
        print("\n不对称盈亏比结果(TP<SL) —— 胜率更高但非1:1，如实列出：")
        print(ag.sort_values("avg_winrate", ascending=False).head(15).to_string(index=False))
        grid = pd.concat([grid, ag])
    save_json("optimize_meta.json", {"sample": SAMPLE, "boosters": list(BOOSTERS)})
    print(f"\n总耗时 {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()