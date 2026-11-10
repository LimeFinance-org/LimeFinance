"""图：OOS 主配置累计净收益 + 各针深每笔净收益（dev 对 OOS）。输出 artifacts/charts/limit_oos.png"""
import json

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from matplotlib import font_manager  # noqa: E402

import wick_config as W  # noqa: E402

FONT = W.ROOT.parent / "跟单" / "指定跟单" / "webui" / "NotoSansSC-Regular.ttf"
if FONT.exists():
    font_manager.fontManager.addfont(str(FONT))
    plt.rcParams["font.family"] = font_manager.FontProperties(fname=str(FONT)).get_name()
plt.rcParams["axes.unicode_minus"] = False
INK, INK2, GRID, SURF, BLUE, ORANGE = "#0b0b0b", "#52514e", "#e4e3df", "#fcfcfb", "#2a78d6", "#eb6834"


def style(ax, title):
    ax.set_facecolor(SURF); ax.grid(axis="y", color=GRID, lw=0.8); ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(GRID)
    ax.tick_params(colors=INK2, labelsize=9); ax.set_title(title, loc="left", color=INK, fontsize=12, pad=10)


tr = pd.read_parquet(W.ARTIFACT_DIR / "limit_oos_trades.parquet").sort_values("exit_time")
rep = json.loads((W.ARTIFACT_DIR / "limit_oos_report.json").read_text())
dev = json.loads((W.ARTIFACT_DIR / "limit_long_only_dev.json").read_text())
n = len(rep["symbols"])
fig, ax = plt.subplots(1, 2, figsize=(14, 5), facecolor=SURF, gridspec_kw={"width_ratios": [1.25, 1]})
eq = tr.set_index("exit_time").net.cumsum() / n * 100
ax[0].axhline(0, color=GRID, lw=1)
ax[0].step(eq.index, eq.values, where="post", color=BLUE, lw=2)
crash = pd.Timestamp("2025-10-10 21:20")
ax[0].annotate("2025-10-10 全市场暴跌\n22 笔同时成交，组合 −3.25%", (crash, eq[eq.index >= crash].iloc[0]), xytext=(pd.Timestamp("2025-03-10"), -1.9),
               textcoords="data", fontsize=9, color=INK2, arrowprops=dict(arrowstyle="-", color=INK2, lw=0.8))
ax[0].annotate(f"{eq.iloc[-1]:+.1f}%", (eq.index[-1], eq.iloc[-1]), xytext=(6, 0), textcoords="offset points", color=INK, fontsize=10, va="center")
ax[0].set_ylabel("累计净收益（占总资金 %）", color=INK2)
style(ax[0], "样本外 2025-01 → 2026-10：接 24σ 下插针（只做多，202 笔）")
ks = [16, 20, 24, 28, 32, 40, 48]
d = [dev[f"k{k}_r0.8_s1.0"]["avg_net_pct"] for k in ks]; o = [rep["long_by_depth"][str(k)]["avg_net_pct"] for k in ks]
x = np.arange(len(ks)); w = 0.38
ax[1].axhline(0, color=INK2, lw=0.8)
ax[1].bar(x - w / 2 - 0.01, d, w, color=BLUE, label="2022–2024（开发期）")
ax[1].bar(x + w / 2 + 0.01, o, w, color=ORANGE, label="2025–2026（样本外）")
for xi, v in zip(x - w / 2, d):
    ax[1].annotate(f"{v:+.2f}", (xi, v), xytext=(0, 3 if v >= 0 else -11), textcoords="offset points", ha="center", fontsize=8, color=INK2)
for xi, v in zip(x + w / 2, o):
    ax[1].annotate(f"{v:+.2f}", (xi, v), xytext=(0, 3 if v >= 0 else -11), textcoords="offset points", ha="center", fontsize=8, color=INK2)
ax[1].set_xticks(x, [f"{k}σ" for k in ks]); ax[1].set_xlabel("针的深度", color=INK2); ax[1].set_ylabel("每笔净收益 %", color=INK2)
ax[1].legend(frameon=False, fontsize=9, labelcolor=INK2, loc="lower left")
style(ax[1], "针越深越赚？开发期成立，样本外不成立")
fig.tight_layout()
(W.ARTIFACT_DIR / "charts").mkdir(exist_ok=True)
fig.savefig(W.ARTIFACT_DIR / "charts" / "limit_oos.png", dpi=150)
print(W.ARTIFACT_DIR / "charts" / "limit_oos.png")
