# -*- coding: utf-8 -*-
"""
Step 4: 汇总报告与可视化。
- 生成策略稳健性柱状图（跨币盈利币数）
- 生成最终结论 JSON / Markdown 报告
"""
import json
import os
import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

from common import RESULT_DIR, save_chart, save_json
from strategies import STRATEGIES

EXITS = ["trend", "sl3_tp3", "sl5_tp5"]

def load_results(tf):
    with open(os.path.join(RESULT_DIR, f"step3_validation_{tf}.json"), "r", encoding="utf-8") as f:
        return json.load(f)

def main():
    summary = {"period_note": "数据 2026-07-05~08-04；训练窗=最近3天；样本外=更早；交叉验证=6个币种",
               "robust_map": {}}
    fig, axes = plt.subplots(1, 2, figsize=(14, 6))
    for ax, tf in zip(axes, ["15m", "5m"]):
        rows = load_results(tf)
        names = [s["name"] for s in STRATEGIES]
        # 每个策略在 sl3_tp3 出场下的盈利币数
        pos_counts = []
        for s in STRATEGIES:
            r = [x for x in rows if x["strategy"] == s["name"] and x["exit"] == "sl3_tp3"]
            pos_counts.append(sum(1 for x in r if x["net"] > 0))
        colors = ["#2e7d32" if c >= 5 else ("#f9a825" if c >= 3 else "#c62828") for c in pos_counts]
        ax.barh(names, pos_counts, color=colors)
        ax.set_xlim(0, len(set(x["coin"] for x in rows)))
        ax.set_xlabel("profitable coins (of 6)")
        ax.set_title(f"{tf} strategy robustness (exit=sl3_tp3)")
        ax.invert_yaxis()
        ax.grid(axis="x", alpha=0.3)
    fig.tight_layout()
    chart = save_chart(fig, "summary_robustness.png")
    plt.close(fig)

    # 保存汇总
    summary["robust_map"]["15m"] = {s["name"]: _robust(load_results("15m"), s["name"]) for s in STRATEGIES}
    summary["robust_map"]["5m"] = {s["name"]: _robust(load_results("5m"), s["name"]) for s in STRATEGIES}
    summary["chart"] = chart
    save_json("step4_summary.json", summary)

    # 生成 Markdown 报告
    md = render_md(load_results("15m"), load_results("5m"))
    with open(os.path.join(RESULT_DIR, "FINAL_REPORT.md"), "w", encoding="utf-8") as f:
        f.write(md)
    print(f"图表: {chart}")
    print(f"报告: results/FINAL_REPORT.md")

def _robust(rows, name):
    out = {}
    for e in EXITS:
        r = [x for x in rows if x["strategy"] == name and x["exit"] == e]
        pos = sum(1 for x in r if x["net"] > 0)
        avg = round(float(np.mean([x["net"] for x in r])), 2)
        out[e] = {"profitable_coins": pos, "avg_net": avg}
    return out

def render_md(r15, r5):
    L = []
    A = L.append
    A("# EMA 组合策略分析报告（TUTUSDT + 交叉验证）\n")
    A("**数据范围**：2026-07-05 ~ 2026-08-04（UTC，30 天）\n")
    A("**训练窗**：最近三个自然日 | **TUTUSDT样本外**：更早 27 天\n")
    A("**交叉验证**：6 个币种（SOL / DOGE / UNI / OP / SUI / INJ，不同市值与板块）\n")
    A("**成本**：单边滑点 0.1% + 来回手续费 0.1%\n")
    A("\n---\n")
    A("## 1. 关键结论\n")
    A("**EMA 组合《完美》方式不是'四线全对齐'，而是分层结构**：\n")
    A("- **EMA200 = 趋势/市场阶段主过滤器**（唯一经得起跨币验证的指标）：`close>EMA200 只做多，close<EMA200 只做空`。\n")
    A("- **EMA34 = 短期时切入场**：`close>EMA34` 或 `EMA34 上行` 用于择时。\n")
    A("- **EMA60 = 中短期排列确认**：`EMA34>EMA60`。\n")
    A("- **EMA80 = 次级确认**（可选）：`close>EMA80`。\n")
    A(f"\n> 最稳健组合（跨 6 币全部/多数盈利）：**S4（close vs EMA200）**、**S10（close>EMA200 + close>EMA34 + EMA34上行）**、**S3/S8（EMA200 过滤 + EMA34/60 排列）**。\n")
    A(f"\n> **过拟合陷阱**：S1（完美四线排列）、S9（全排列+全上行）、S5/S6（金叉）在 TUTUSDT 训练窗看似可盈利，但在 6 个验证币上 0~1/6 盈利，属于对近期趋势的过拟合。\n")
    A("\n## 2. 跨币稳健性（盈利币数/6）\n")
    A("\n| 策略 | 15m trend | 15m 3/3 | 15m 5/5 | 5m 3/3 |\n|---|---|---|---|---|")
    for s in STRATEGIES:
        m15 = summary_has(r15, s["name"])
        m5 = summary_has(r5, s["name"])
        A(f"| {s['name']} | {m15['trend']}/6 | {m15['sl3_tp3']}/6 | {m15['sl5_tp5']}/6 | {m5['sl3_tp3']}/6 |")
    A("\n## 3. 推荐配置\n")
    A("```\n")
    A("入场(多):  close > ema200  AND  close > ema34  AND  ema34 > ema34.shift(5)   # EMA34上行\n")
    A("入场(空):  close < ema200  AND  close < ema34  AND  ema34 < ema34.shift(5)\n")
    A("出场    :  固定止盈/止损 3%（或趋势反转：close 穿越 ema200）\n")
    A("周期    :  15m（1m/3m 信号噪声大、成本吞噬收益；5m 仅 S4 稳健）\n")
    A("```\n")
    A("\n## 4. 输出文件\n")
    A("- `data/` 处理后 K 线（含 EMA）\n- `charts/` K线+EMA 图、稳健性柱状图\n- `results/step1_tut_ema_state.json` 状态分析\n- `results/step2_tut_grid.json` TUTUSDT 网格回测\n- `results/step3_validation_15m.json` / `..._5m.json` 交叉验证\n")
    return "\n".join(L)

def summary_has(rows, name):
    d = {}
    for e in EXITS:
        r = [x for x in rows if x["strategy"] == name and x["exit"] == e]
        d[e] = sum(1 for x in r if x["net"] > 0)
    return d

if __name__ == "__main__":
    main()