# -*- coding: utf-8 -*-
"""
Step 7: 提升胜率专项搜索。
低胜率根源 = 价格贴着 EMA200 反复穿越的 whipsaw（假信号）。
对策：在 EMA200 附近设"死区"(buffer)，只有价格明显凌驾/跌破才进场。

对每个配置在 7 个币上回测，输出：平均胜率 / 平均净利 / 盈利币数。
关键权衡：胜率↑ 往往净利↓，要找"两者都不差"的配置。
周期：15m（胜率已较高的配置）+ 5m（检验一般化）。
"""
import numpy as np
from common import (MAIN_COIN, VAL_COINS, load_kline, add_emas, backtest,
                    save_json)
from strategies import STRATEGIES

COINS = [MAIN_COIN] + VAL_COINS


def make_conditions(df, buffer, need_align=False, need_abv34=False):
    close = df["close"]
    e200 = df["ema200"]
    e34 = df["ema34"]
    e60 = df["ema60"]
    # 死区：多头需 close > ema200*(1+buffer)，空头需 close < ema200*(1-buffer)
    long_cond = close > e200 * (1 + buffer)
    short_cond = close < e200 * (1 - buffer)
    if need_align:
        long_cond = long_cond & (e34 > e60)
        short_cond = short_cond & (e34 < e60)
    if need_abv34:
        long_cond = long_cond & (close > e34)
        short_cond = short_cond & (close < e34)
    return long_cond, short_cond


# 配置表：buffer + 是否加排列/站上EMA34 + SL/TP
CONFIGS = [
    ("base_3_3",           0.00, False, False, 0.03, 0.03),
    ("buf0.5%_3_3",        0.005, False, False, 0.03, 0.03),
    ("buf1%_3_3",          0.010, False, False, 0.03, 0.03),
    ("buf1.5%_3_3",        0.015, False, False, 0.03, 0.03),
    ("buf1%+align_3_3",    0.010, True,  False, 0.03, 0.03),
    ("buf1%+abv34_3_3",    0.010, False, True,  0.03, 0.03),
    ("buf1%_3_2",          0.010, False, False, 0.03, 0.02),
    ("buf1%_3_1.5",        0.010, False, False, 0.03, 0.015),
    ("buf1%_2_1.5",        0.010, False, False, 0.02, 0.015),
]


def evaluate(tf):
    print("\n" + "=" * 104)
    print(f"提升胜率搜索（周期 {tf}，7 币，30 天）")
    print("=" * 104)
    print(f"{'配置':<16}{'平均胜率%':>10}{'平均净利%':>10}{'盈利币/7':>9}  {'备注'}")
    results = []
    for name, buf, align, abv34, sl, tp in CONFIGS:
        nets, wrs = [], []
        for c in COINS:
            df = add_emas(load_kline(c, tf))
            lc, sc = make_conditions(df, buf, align, abv34)
            _, st = backtest(df, lc, sc, sl=sl, tp=tp)
            nets.append(st["net"]); wrs.append(st["winrate"])
        avg_wr = round(float(np.mean(wrs)), 1)
        avg_net = round(float(np.mean(nets)), 1)
        robust = sum(1 for n in nets if n > 0)
        note = ""
        if robust >= 6 and avg_wr >= 45:
            note = "★ 胜率+稳健双优"
        elif avg_net < 0:
            note = "净利转负，不可取"
        results.append(dict(name=name, tf=tf, avg_wr=avg_wr, avg_net=avg_net,
                            robust=robust, wins7=robust))
        print(f"{name:<16}{avg_wr:>9.1f}{avg_net:>9.1f}{robust:>5}/7  {note}")
    return results


if __name__ == "__main__":
    final = {"15m": evaluate("15m"), "5m": evaluate("5m")}
    save_json("step7_winrate_search.json", final)
    print("\n[保存] results/step7_winrate_search.json")