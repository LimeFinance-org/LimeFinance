# -*- coding: utf-8 -*-
"""
Step 1: TUTUSDT 最近三个自然日 / 最近一周 的 EMA 状态分析（1m/3m/5m/15m）
输出：各时间周期 EMA 当前值、排列状态、交叉事件、价格相对 EMA 位置，
并保存处理后的数据与 K 线+EMA 图、状态统计。
"""
import os
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

from common import (MAIN_COIN, TIMEFRAMES, EMA_LENS, DATA_PROC, CHARTS_DIR,
                    load_kline, add_emas, save_json, save_chart, UTC_END)

COLORS = {34: "tab:blue", 60: "tab:orange", 80: "tab:purple", 200: "tab:red"}

def recent_rows(df, days):
    """取最近 N 个自然日（含）的数据。"""
    start = UTC_END - pd.Timedelta(days=days)
    return df.loc[df.index > start]

def analyze_tf(tf):
    df = load_kline(MAIN_COIN, tf)
    df = add_emas(df)
    last = df.iloc[-1]
    w3 = recent_rows(df, 3)   # 最近3天
    w7 = recent_rows(df, 7)   # 最近1周

    e34, e60, e80, e200 = last["ema34"], last["ema60"], last["ema80"], last["ema200"]
    alignment = "多头排列" if (e34 > e60 > e80 > e200) else \
                "空头排列" if (e34 < e60 < e80 < e200) else "混合/纠缠"

    # 最近3天与1周的排列状态分布
    def state_dist(sub):
        bull = ((sub["ema34"] > sub["ema60"]) & (sub["ema60"] > sub["ema80"]) & (sub["ema80"] > sub["ema200"])).sum()
        bear = ((sub["ema34"] < sub["ema60"]) & (sub["ema60"] < sub["ema80"]) & (sub["ema80"] < sub["ema200"])).sum()
        mix  = len(sub) - bull - bear
        return dict(bull=int(bull), bear=int(bear), mix=int(mix))

    # 交叉事件（最近3天）
    _s34, _s60, _s200 = df["ema34"], df["ema60"], df["ema200"]
    cr_34_60 = ((_s34 > _s60) & (_s34.shift(1) <= _s60.shift(1))).loc[w3.index]
    cr_34_200 = ((_s34 > _s200) & (_s34.shift(1) <= _s200.shift(1))).loc[w3.index]
    cross_60_dn = ((_s34 < _s60) & (_s34.shift(1) >= _s60.shift(1))).loc[w3.index]
    cross_200_dn = ((_s34 < _s200) & (_s34.shift(1) >= _s200.shift(1))).loc[w3.index]

    dist3 = state_dist(w3)
    dist7 = state_dist(w7)

    # 价格相对 EMA 位置（最近3天末）
    c = last["close"]
    price_pos = {
        "abv_34": c > e34, "abv_60": c > e60, "abv_80": c > e80, "abv_200": c > e200,
        "dist_34_pct": round((c - e34) / e34 * 100, 3),
        "dist_200_pct": round((c - e200) / e200 * 100, 3),
    }

    # 保存处理后的数据
    df.to_csv(os.path.join(DATA_PROC, f"{MAIN_COIN}_{tf}_processed.csv"))

    # 画图：最近7天
    fig, ax = plt.subplots(figsize=(12, 5))
    seg = w7
    ax.plot(seg["close"], color="black", lw=1.2, label="Close")
    for n in EMA_LENS:
        ax.plot(seg[f"ema{n}"], color=COLORS[n], lw=1.0, label=f"EMA{n}")
    ax.set_title(f"{MAIN_COIN} {tf} last 7 days: Close + EMA34/60/80/200")
    ax.legend(loc="best", fontsize=8)
    ax.grid(alpha=0.3)
    save_path = os.path.join(CHARTS_DIR, f"{MAIN_COIN}_{tf}_recent_week.png")
    save_chart(fig, f"{MAIN_COIN}_{tf}_recent_week.png")
    plt.close(fig)

    return {
        "tf": tf, "bars_3d": len(w3), "bars_7d": len(w7),
        "ema_current": {n: round(last[f"ema{n}"], 8) for n in EMA_LENS},
        "close_last": round(c, 8),
        "alignment": alignment,
        "state_3d": dist3, "state_7d": dist7,
        "price_pos": price_pos,
        "cross_34_60_up_3d": int(cr_34_60.sum()),
        "cross_34_200_up_3d": int(cr_34_200.sum()),
        "cross_34_60_dn_3d": int(cross_60_dn.sum()),
        "cross_34_200_dn_3d": int(cross_200_dn.sum()),
        "chart": f"charts/{MAIN_COIN}_{tf}_recent_week.png",
    }

def main():
    results = []
    print("=" * 100)
    print(f"{MAIN_COIN} EMA 状态分析（数据截至 {UTC_END} UTC）")
    print("=" * 100)
    for tf in TIMEFRAMES:
        r = analyze_tf(tf)
        results.append(r)
        print(f"\n[周期 {tf}]  最近3天bars={r['bars_3d']}  最近1周bars={r['bars_7d']}")
        print(f"  收盘价={r['close_last']}  当前排列={r['alignment']}")
        print(f"  EMA34={r['ema_current'][34]}  EMA60={r['ema_current'][60]}  "
              f"EMA80={r['ema_current'][80]}  EMA200={r['ema_current'][200]}")
        print(f"  最近3天排列分布: 多头={r['state_3d']['bull']} 空头={r['state_3d']['bear']} "
              f"纠缠={r['state_3d']['mix']}")
        print(f"  最近1周排列分布: 多头={r['state_7d']['bull']} 空头={r['state_7d']['bear']} "
              f"纠缠={r['state_7d']['mix']}")
        print(f"  价格相对EMA: >34:{r['price_pos']['abv_34']} >60:{r['price_pos']['abv_60']} "
              f">80:{r['price_pos']['abv_80']} >200:{r['price_pos']['abv_200']}  "
              f"(距34 {r['price_pos']['dist_34_pct']}% 距200 {r['price_pos']['dist_200_pct']}%)")
        print(f"  最近3天交叉: 34上穿60={r['cross_34_60_up_3d']} 34下穿60={r['cross_34_60_dn_3d']} "
              f"34上穿200={r['cross_34_200_up_3d']} 34下穿200={r['cross_34_200_dn_3d']}")
        print(f"  图表: {r['chart']}")

    save_json("step1_tut_ema_state.json", results)
    print(f"\n[保存] 处理数据 -> data/，图表 -> charts/，结果 -> results/step1_tut_ema_state.json")

if __name__ == "__main__":
    main()