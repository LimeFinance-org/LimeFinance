# -*- coding: utf-8 -*-
"""
Step 2: TUTUSDT 上对 10 个 EMA 组合策略做网格回测（1m/3m/5m/15m）。
划分：
  训练窗 = 最近三个自然日（TRAIN_DAYS）
  样本外 = 更早数据（07-05 ~ 训练窗起点前）
目的：找出"训练窗盈利且样本外不失效"的策略组合（防过拟合核心手段）。
"""
import pandas as pd

from common import (MAIN_COIN, TIMEFRAMES, load_kline, add_emas, backtest,
                    save_json, UTC_END, TRAIN_DAYS)
from strategies import STRATEGIES


def run_window(df, lc, sc, sl, tp, max_bars):
    trades, stats = backtest(df, lc, sc, sl=sl, tp=tp, max_bars=max_bars)
    return stats


def main():
    all_rows = []
    for tf in TIMEFRAMES:
        df = load_kline(MAIN_COIN, tf)
        df = add_emas(df)
        train_start = UTC_END - pd.Timedelta(days=TRAIN_DAYS)
        train_df = df.loc[df.index > train_start]
        oos_df   = df.loc[df.index <= train_start]

        # 每种出场方式
        exits = {
            "trend": dict(sl=None, tp=None, max_bars=None),          # 持有到反向信号
            "sl3_tp3": dict(sl=0.03, tp=0.03, max_bars=None),        # 3%/3% 固定止盈止损
            "sl5_tp5": dict(sl=0.05, tp=0.05, max_bars=None),
            "hold12h": dict(sl=None, tp=None, max_bars=None),        # 下面单独处理最大持有
        }

        for s in STRATEGIES:
            lc_full = s["long_fn"](df)
            sc_full = s["short_fn"](df)
            for exit_name, e in exits.items():
                tr = run_window(train_df, lc_full.loc[train_df.index],
                                sc_full.loc[train_df.index], e["sl"], e["tp"], e["max_bars"])
                oos = run_window(oos_df, lc_full.loc[oos_df.index],
                                 sc_full.loc[oos_df.index], e["sl"], e["tp"], e["max_bars"])
                tr_stats = {k: v for k, v in tr.items()}
                oos_stats = {k: v for k, v in oos.items()}
                all_rows.append({
                    "coin": MAIN_COIN, "tf": tf, "strategy": s["name"],
                    "exit": exit_name, "desc": s["desc"],
                    "train_trades": tr_stats["trades"], "train_winrate": tr_stats["winrate"],
                    "train_net": tr_stats["net"], "train_pf": tr_stats["profit_factor"],
                    "oos_trades": oos_stats["trades"], "oos_winrate": oos_stats["winrate"],
                    "oos_net": oos_stats["net"], "oos_pf": oos_stats["profit_factor"],
                })

    save_json("step2_tut_grid.json", all_rows)

    # 打印：按 tf+exit 汇总，展示训练窗净利与样本外净利
    print("=" * 130)
    print(f"{MAIN_COIN} 策略网格回测：训练窗=最近{TRAIN_DAYS}天，样本外=更早数据")
    print("指标含义: 训练净利/样本外净利 均为累计收益率(%)；胜率%")
    print("=" * 130)
    for tf in TIMEFRAMES:
        print(f"\n########## 周期 {tf} ##########")
        for exit_name in ["trend", "sl3_tp3", "sl5_tp5"]:
            print(f"\n-- 出场={exit_name} --")
            print(f"{'策略':<22}{'train净利':>10}{'train%':>8}{'train笔':>8}  "
                  f"{'OOS净利':>10}{'OOS%':>8}{'OOS笔':>8}  {'一致性':>6}")
            for r in all_rows:
                if r["tf"] == tf and r["exit"] == exit_name:
                    # 一致性：训练与OOS净利同号
                    both = (r["train_net"] > 0) == (r["oos_net"] > 0)
                    flag = "OK" if both else "BAD"
                    print(f"{r['strategy']:<22}{r['train_net']:>9.1f}%{r['train_winrate']:>7.1f}%"
                          f"{r['train_trades']:>8}  {r['oos_net']:>9.1f}%{r['oos_winrate']:>7.1f}%"
                          f"{r['oos_trades']:>8}  {flag:>6}")

    print("\n[保存] results/step2_tut_grid.json")

if __name__ == "__main__":
    main()