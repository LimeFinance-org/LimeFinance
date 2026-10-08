# -*- coding: utf-8 -*-
"""
Step 3: 交叉验证——用 6 个不同市值/板块的币种验证策略泛化能力。
重点验证在 TUTUSDT 上表现稳健的策略（S4/S10/排列类），
判定标准：跨币种盈利一致性（多少个币盈利）+ 平均胜率/净利。
主周期 15m（配合 5m 复核）。
"""
import numpy as np
import pandas as pd

from common import (VAL_COINS, load_kline, add_emas, backtest, save_json)
from strategies import STRATEGIES

EXITS = {
    "trend":  dict(sl=None, tp=None, max_bars=None),
    "sl3_tp3": dict(sl=0.03, tp=0.03, max_bars=None),
    "sl5_tp5": dict(sl=0.05, tp=0.05, max_bars=None),
}


def main():
    # 主周期 15m，复核 5m
    for tf in ["15m", "5m"]:
        rows = []
        agg = {s["name"]: {e: [] for e in EXITS} for s in STRATEGIES}

        for coin in VAL_COINS:
            df = load_kline(coin, tf)
            df = add_emas(df)
            for s in STRATEGIES:
                lc = s["long_fn"](df)
                sc = s["short_fn"](df)
                for e_name, e in EXITS.items():
                    trades, stats = backtest(df, lc, sc, sl=e["sl"], tp=e["tp"], max_bars=e["max_bars"])
                    rows.append({
                        "coin": coin, "tf": tf, "strategy": s["name"], "exit": e_name,
                        "trades": stats["trades"], "winrate": stats["winrate"],
                        "net": stats["net"], "pf": stats["profit_factor"],
                    })
                    agg[s["name"]][e_name].append(stats["net"])

        save_json(f"step3_validation_{tf}.json", rows)

        # 汇总报告：每个策略 × 出场，跨 6 币的一致性
        print("=" * 130)
        print(f"交叉验证（{tf}，{len(VAL_COINS)} 个币：{', '.join(VAL_COINS)}）")
        print("跨币盈利一致性 = 净利>0 的币数/总币数；平均净利 = 各币净利均值(%)")
        print("=" * 130)
        for s in STRATEGIES:
            for e_name in EXITS:
                nets = agg[s["name"]][e_name]
                pos = sum(1 for n in nets if n > 0)
                avg = round(float(np.mean(nets)), 2)
                flag = "ROBUST" if pos >= 5 else ("OK" if pos >= 3 else "WEAK")
                print(f"{s['name']:<22} 出场={e_name:<8} 盈利币 {pos}/{len(VAL_COINS)}  "
                      f"平均净利 {avg:>8.1f}%  {flag}")

        # 展示每个币 × 关键策略（sl3_tp3）详情
        print("\n" + "=" * 130)
        print(f"各币种详情（{tf}，出场=sl3_tp3）：")
        print("=" * 130)
        key = ["S4_price_abv200", "S10_abv200_abv34slope", "S9_all_rising_alignment",
               "S1_full_alignment", "S3_align2_abv200"]
        for coin in VAL_COINS:
            print(f"\n-- {coin} --")
            for s in key:
                r = next(x for x in rows if x["coin"] == coin and x["strategy"] == s and x["exit"] == "sl3_tp3")
                print(f"  {s:<24} 净利={r['net']:>8.1f}%  胜率={r['winrate']:>5.1f}%  笔数={r['trades']}")
        print(f"\n[保存] results/step3_validation_{tf}.json")

if __name__ == "__main__":
    main()