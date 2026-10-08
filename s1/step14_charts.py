# -*- coding: utf-8 -*-
"""
Step 14: 一币一图可视化。
对 kline_1mos 每个币(15m)回测最终方案 SL6%/TP3%(扣成本)：
  - 真实K线(蜡烛) + EMA200
  - 标注: 做多▲ / 做空▼ / 平多(净利) / 平空(净利)
  - 下方子图: 累计收益曲线
  - 标题含该币累计净利
存到 s1/结果图/<币>.png
"""
import os
import glob
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import collections as mc
# 中文字体（Windows 环境）
plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "Arial Unicode MS"]
plt.rcParams["axes.unicode_minus"] = False

from common import DATA_RAW, load_kline, add_emas, backtest

TF = "15m"; SL = 0.06; TP = 0.03
MIN_BARS = 350
OUT_DIR = r"c:\Users\baby\Desktop\LimeFinance\s1\结果图"
os.makedirs(OUT_DIR, exist_ok=True)

UP = "#e74c3c"      # 涨(红)
DN = "#2ecc71"      # 跌(绿)
# 用蓝/橙区分多空标注
LONG_C = "#1f77b4"; SHORT_C = "#ff7f0e"


def plot_coin(sym, df, trades):
    close = df["close"].values
    high  = df["high"].values
    low   = df["low"].values
    openp = df["open"].values
    n = len(df)
    x = np.arange(n)

    fig, (ax, ax2) = plt.subplots(2, 1, figsize=(120, 16),
                                  gridspec_kw={"height_ratios": [3.4, 1]},
                                  sharex=True)
    fig.subplots_adjust(left=0.03, right=0.995, top=0.95, bottom=0.04)

    # ---- 蜡烛图（LineCollection 矢量化，快） ----
    up = openp <= close
    upcol, dncol = "#e74c3c", "#2ecc71"
    # 影线
    wick_seg = [((i, low[i]), (i, high[i])) for i in range(n)]
    wick_col = [upcol if up[i] else dncol for i in range(n)]
    ax.add_collection(mc.LineCollection(wick_seg, colors=wick_col, linewidths=0.6, alpha=0.8))
    # 实体（用粗竖线表示）
    body_seg = [((i - 0.35, openp[i]), (i + 0.35, close[i])) for i in range(n)]
    body_col = [upcol if up[i] else dncol for i in range(n)]
    ax.add_collection(mc.LineCollection(body_seg, colors=body_col, linewidths=2.2, alpha=0.9))
    ax.set_xlim(-1, n)
    ymin = min(min(low), min(openp), min(close)); ymax = max(max(high), max(openp), max(close))
    span = (ymax - ymin)
    FIGW = 120.0                             # 图宽(英寸)
    bars_per_inch = n / (FIGW * 0.94)
    renderer = fig.canvas.get_renderer()
    font_prop = plt.matplotlib.font_manager.FontProperties(family="Microsoft YaHei", size=7)

    # EMA200
    ax.plot(x, df["ema200"].values, color="#7f8c8d", linewidth=1.0, label="EMA200")

    # ---- 交易标注：两行窄标签 + 贪心分层 + 自动扩展标注区，保证标签互不重叠且不溢出 ----
    cum = np.zeros(n)
    yy = 0.0
    top_lab, bot_lab = [], []
    for t in trades:
        ei, xi = t["ei"], t["xi"]
        ret = t["ret"]
        if t["side"] == "L":
            top_lab.append((ei, low[ei], f"开多\n{t['entry']:.5g}", LONG_C))
            top_lab.append((xi, high[xi], f"平多 {ret*100:+.1f}%\n{t['exit']:.5g}", LONG_C))
        else:
            bot_lab.append((ei, high[ei], f"开空\n{t['entry']:.5g}", SHORT_C))
            bot_lab.append((xi, low[xi], f"平空 {ret*100:+.1f}%\n{t['exit']:.5g}", SHORT_C))
        yy += ret
        cum[ei:xi + 1] = yy

    def width_bars(text):
        """取多行文本中最宽一行的宽度(像素)换算成bar数。"""
        w = max((renderer.get_text_width_height_descent(
                     line, font_prop, ismath=False)[0] for line in text.split("\n")))
        return (w / fig.dpi) * bars_per_inch

    BUFFER = 4.0   # 标签间横向缓冲(bar)

    def assign(labels):
        """贪心分层，返回每标签的泳道号 li 与总泳道数。"""
        labels.sort(key=lambda r: r[0])
        lanes = []          # lanes[k] = 该泳道最后一个标签的右边界(xbar)
        res = []
        for xbar, anchor, text, color in labels:
            half = width_bars(text) / 2.0
            left = xbar - half - BUFFER
            li = next((k for k, re in enumerate(lanes) if left >= re), len(lanes))
            if li == len(lanes):
                lanes.append(xbar + half)
            else:
                lanes[li] = xbar + half
            res.append((xbar, anchor, text, color, li))
        return res, len(lanes)

    top_res, ntop = assign(top_lab)
    bot_res, nbot = assign(bot_lab)

    # 自动扩展标注区高度，容纳全部泳道，杜绝溢出
    margin = 0.05 * span
    lane_h = 0.055 * span
    top_extent = margin + ntop * lane_h
    bot_extent = margin + nbot * lane_h
    ax.set_ylim(ymin - bot_extent, ymax + top_extent)

    def draw(res, zone):
        for xbar, anchor, text, color, li in res:
            if zone == "top":
                ly = ymax + margin + lane_h * (li + 0.5)
            else:
                ly = ymin - margin - lane_h * (li + 0.5)
            ax.plot([xbar, xbar], [anchor, ly], color=color, linewidth=0.6, alpha=0.55, zorder=2)
            va = "bottom" if zone == "top" else "top"
            ax.annotate(text, (xbar, ly), xytext=(0, 3 if zone == "top" else -3),
                        textcoords="offset points", color="white", fontsize=7, ha="center", va=va,
                        bbox=dict(boxstyle="round,pad=0.2", fc=color, ec="none", alpha=0.9), zorder=3)

    draw(top_res, "top")
    draw(bot_res, "bot")

    # 累计收益曲线
    ax2.plot(x, cum * 100, color="#2c3e50", linewidth=1.0)
    ax2.axhline(0, color="#bdc3c7", linewidth=0.6, linestyle="--")
    ax2.set_ylabel("累计净利%")
    ax2.fill_between(x, 0, cum * 100, where=(cum >= 0), color="#27ae60", alpha=0.25)
    ax2.fill_between(x, 0, cum * 100, where=(cum < 0), color="#c0392b", alpha=0.25)

    total = cum[-1] * 100
    wins = sum(1 for t in trades if t["ret"] > 0)
    ax.set_title(f"{sym}  [{TF}]  做多{sum(1 for t in trades if t['side']=='L')}笔/做空{sum(1 for t in trades if t['side']=='S')}笔  "
                 f"胜率{wins/max(1,len(trades))*100:.0f}%  累计净利 {total:+.1f}%", fontsize=11)
    ax.legend(loc="upper left", fontsize=8)
    ax.set_ylabel("价格")
    ax2.set_xlabel("K线序号（15m）")

    out = os.path.join(OUT_DIR, f"{sym}.png")
    fig.savefig(out, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return dict(coin=sym, net=round(total, 2), trades=len(trades),
                wins=wins, wr=round(wins / max(1, len(trades)) * 100, 1))


def main():
    import sys
    only = sys.argv[1] if len(sys.argv) > 1 else None
    files = sorted(glob.glob(os.path.join(DATA_RAW, TF, "*_15m.csv")))
    if only:
        files = [f for f in files if only.upper() in os.path.basename(f).upper()]
    print(f"共 {len(files)} 个币，开始生成图表...")
    summary = []
    done = 0
    for f in files:
        sym = os.path.basename(f).replace("_15m.csv", "")
        try:
            df = add_emas(load_kline(sym, TF))
        except Exception:
            continue
        if len(df) < MIN_BARS:
            continue
        c = df["close"]; e200 = df["ema200"]
        trades, _ = backtest(df, c > e200, c < e200, sl=SL, tp=TP)
        if not trades:
            continue
        summary.append(plot_coin(sym, df, trades))
        done += 1
        if done % 50 == 0:
            print(f"  已生成 {done} 张")

    # 汇总
    s = pd.DataFrame(summary).sort_values("net", ascending=False)
    print("\n=== 结果汇总 ===")
    print(f"生成图表 {len(s)} 张，盈利币 {int((s['net']>0).sum())} / {len(s)}")
    print(f"累计净利合计: {s['net'].sum():+.1f}%   平均: {s['net'].mean():+.1f}%")
    print("\nTop10 盈利:")
    print(s.head(10).to_string(index=False))
    print("\nBottom5:")
    print(s.tail(5).to_string(index=False))
    s.to_csv(os.path.join(OUT_DIR, "_汇总.csv"), index=False)
    print(f"\n[完成] 图表与汇总已存至 {OUT_DIR}")


if __name__ == "__main__":
    main()