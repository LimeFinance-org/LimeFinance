# -*- coding: utf-8 -*-
"""
Step 8: 用 kline_1mos 内全部 15m 币种做大规模验证。
对比两个配置：
  base    : close vs EMA200，止盈3%/止损3%
  highWR  : 死区1% + 止盈1.5%/止损3%（提升胜率版）
统计：整体胜率分布 / 平均净利 / 盈利币占比 / 大市值币单独看。
EMA200 需预热，剔除数据不足(bar<350)的币。
"""
import os
import glob
import numpy as np
import pandas as pd

from common import (DATA_RAW, load_kline, add_emas, backtest, save_json)

TF = "15m"
MIN_BARS = 350
# 大市值币（记忆约束：信号接近随机）
LARGE = {"BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "ADAUSDT",
         "DOGEUSDT", "LINKUSDT", "AVAXUSDT", "DOTUSDT"}


def run_all():
    files = sorted(glob.glob(os.path.join(DATA_RAW, TF, "*_15m.csv")))
    rows = []
    for f in files:
        sym = os.path.basename(f).replace("_15m.csv", "")
        try:
            df = add_emas(load_kline(sym, TF))
        except Exception:
            continue
        if len(df) < MIN_BARS:
            continue
        close = df["close"]; e200 = df["ema200"]
        # 基线
        _, b = backtest(df, close > e200, close < e200, sl=0.03, tp=0.03)
        # 高胜率版：死区1% + TP1.5% / SL3%
        lc = close > e200 * 1.01
        sc = close < e200 * 0.99
        _, h = backtest(df, lc, sc, sl=0.03, tp=0.015)
        rows.append({
            "coin": sym, "large": sym in LARGE,
            "base_net": b["net"], "base_wr": b["winrate"], "base_n": b["trades"],
            "hw_net": h["net"], "hw_wr": h["winrate"], "hw_n": h["trades"],
        })
    return rows


def report(rows):
    df = pd.DataFrame(rows)
    print("=" * 110)
    print(f"大规模验证：{TF}，共 {len(df)} 个币（剔除bar<{MIN_BARS}的币）")
    print("=" * 110)
    for tag, sub in [("全部币", df), ("非大市值币", df[~df["large"]]), ("大市值币", df[df["large"]])]:
        if len(sub) == 0:
            continue
        print(f"\n### {tag}（{len(sub)} 币）")
        for col, label in [("base", "基线 3%/3%"), ("hw", "高胜率版 死区1%+TP1.5/SL3")]:
            net = sub[f"{col}_net"]; wr = sub[f"{col}_wr"]
            prof = (net > 0).mean() * 100
            print(f"  {label:<24} 平均胜率={wr.mean():>5.1f}%  中位胜率={wr.median():>5.1f}%  "
                  f"平均净利={net.mean():>7.1f}%  盈利币占比={prof:>5.1f}%  "
                  f"信号总数={sub[f'{col}_n'].sum()}")
        # 胜率分布
        print(f"  高胜率版胜率分布: >=60%: {(wr>=60).mean()*100:.1f}%币  "
              f"50-60%: {((wr>=50)&(wr<60)).mean()*100:.1f}%币  <50%: {(wr<50).mean()*100:.1f}%币")
    return df


if __name__ == "__main__":
    rows = run_all()
    df = report(rows)
    save_json("step8_validate_all_15m.json",
              {"tf": TF, "n_coins": len(df), "rows": df.to_dict("records")})
    print("\n[保存] results/step8_validate_all_15m.json")