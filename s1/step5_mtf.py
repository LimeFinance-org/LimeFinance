# -*- coding: utf-8 -*-
"""
Step 5: 多时间框架(MTF)组合验证。
思路：更高时间框架(15m) 的 EMA 状态作为"regime 过滤器"，低时间框架(5m/3m) 负责执行信号。
如果 HTF 过滤能提升胜率且跨币稳健，则说明多周期组合更优；否则维持单周期。

对齐方式：HTF 信号按时间前向填充(fill)到 LTF 每个 bar。
评估：TUTUSDT + 6 个验证币，全程 30 天，对比单周期基线。
"""
import numpy as np
import pandas as pd

from common import (MAIN_COIN, VAL_COINS, load_kline, add_emas, backtest,
                    save_json)
from strategies import STRATEGIES

SL3 = dict(sl=0.03, tp=0.03, max_bars=None)
TREND = dict(sl=None, tp=None, max_bars=None)


def align_htf_to_ltf(htf_series, ltf_index):
    """把 HTF 序列前向填充对齐到 LTF 时间索引。"""
    return htf_series.reindex(ltf_index, method="ffill").fillna(False)


def htf_regime(df_htf):
    """HTF 状态：多头只有 close>EMA200 时为真。"""
    return df_htf["close"] > df_htf["ema200"]


def htf_align(df_htf):
    """HTF 排列：EMA34>EMA60 时为真。"""
    return df_htf["ema34"] > df_htf["ema60"]


def run_coin(coin, combos):
    """对某个币运行所有组合，返回 {comb_name: stats}。"""
    out = {}
    # 5m / 3m 低周期执行，15m 高周期过滤
    ltfs = {"5m": load_kline(coin, "5m"), "3m": load_kline(coin, "3m")}
    htf = add_emas(load_kline(coin, "15m"))

    regime = htf_regime(htf)
    align = htf_align(htf)

    for ltf_name, df in ltfs.items():
        df = add_emas(df)
        idx = df.index
        regime_l = align_htf_to_ltf(regime, idx)
        align_l = align_htf_to_ltf(align, idx)

        # 低周期基础信号：S4 与 S10
        s4 = STRATEGIES[3]   # S4_price_abv200
        s10 = STRATEGIES[9]  # S10_abv200_abv34slope
        lc4, sc4 = s4["long_fn"](df), s4["short_fn"](df)
        lc10, sc10 = s10["long_fn"](df), s10["short_fn"](df)

        for exit_name, e in [("sl3tp3", SL3), ("trend", TREND)]:
            # 基线：单周期
            out[f"{ltf_name}_S4_{exit_name}"] = backtest(df, lc4, sc4, **e)[1]
            out[f"{ltf_name}_S10_{exit_name}"] = backtest(df, lc10, sc10, **e)[1]
            # MTF：低周期信号 + 15m regime (多空都过滤)
            out[f"{ltf_name}_S4+15mReg_{exit_name}"] = \
                backtest(df, lc4 & regime_l, sc4 & ~regime_l, **e)[1]
            out[f"{ltf_name}_S10+15mReg_{exit_name}"] = \
                backtest(df, lc10 & regime_l, sc10 & ~regime_l, **e)[1]
            # MTF：低周期信号 + 15m regime + 15m排列
            out[f"{ltf_name}_S10+15mRegAlign_{exit_name}"] = \
                backtest(df, lc10 & regime_l & align_l, sc10 & ~regime_l & ~align_l, **e)[1]
    return out


def main():
    combos_order = [
        "5m_S4_sl3tp3", "5m_S4+15mReg_sl3tp3",
        "5m_S10_sl3tp3", "5m_S10+15mReg_sl3tp3", "5m_S10+15mRegAlign_sl3tp3",
        "3m_S10_sl3tp3", "3m_S10+15mReg_sl3tp3",
        "5m_S4_trend", "5m_S4+15mReg_trend",
    ]
    coins = [MAIN_COIN] + VAL_COINS
    per_coin = {}
    agg = {c: {"nets": [], "wins": []} for c in combos_order}

    for coin in coins:
        res = run_coin(coin, combos_order)
        per_coin[coin] = res
        for c in combos_order:
            if c in res:
                agg[c]["nets"].append(res[c]["net"])
                agg[c]["wins"].append(1 if res[c]["net"] > 0 else 0)

    # 汇总对比
    print("=" * 108)
    print("多时间框架(MTF)组合验证：低周期执行 + 15m 高周期过滤")
    print(f"币种数={len(coins)}（TUTUSDT + 6验证币）  全程30天，成本0.1%滑点+0.1%手续费")
    print("=" * 108)
    print(f"{'组合':<26}{'平均净利%':>10}{'盈利币/总数':>12}{'平均胜率%':>10}  {'结论':>10}")
    for c in combos_order:
        nets = agg[c]["nets"]
        if not nets:
            continue
        avg_net = round(float(np.mean(nets)), 2)
        wins = sum(agg[c]["wins"])
        # 平均胜率
        wr = []
        for coin in coins:
            wr.append(per_coin[coin][c]["winrate"])
        avg_wr = round(float(np.mean(wr)), 1)
        verdict = "MTF优" if wins >= 5 else ("单T稍好" if wins >= 3 else "差")
        print(f"{c:<26}{avg_net:>9.1f}%{wins:>4}/{len(coins):<7}{avg_wr:>9.1f}%  {verdict:>8}")

    save_json("step5_mtf_validation.json", per_coin)
    print("\n[保存] results/step5_mtf_validation.json")

if __name__ == "__main__":
    main()