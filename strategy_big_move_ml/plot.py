"""可视化：大涨大跌标注图、OOS 交易图、OOS 权益曲线。

python plot.py labels --symbol BTCUSDT --start 2024-01-01 --end 2024-06-30
python plot.py trades --symbol ETHUSDT --start 2025-01-01 --end 2025-12-31
python plot.py equity
输出到 artifacts/charts/
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402
from matplotlib import font_manager  # noqa: E402

import config as C  # noqa: E402

FONT = C.ROOT.parent / "跟单" / "指定跟单" / "webui" / "NotoSansSC-Regular.ttf"
if FONT.exists():
    font_manager.fontManager.addfont(str(FONT))
    plt.rcParams["font.family"] = font_manager.FontProperties(fname=str(FONT)).get_name()
plt.rcParams["axes.unicode_minus"] = False

INK, INK2, GRID, SURF = "#0b0b0b", "#52514e", "#e4e3df", "#fcfcfb"
UP, DOWN, NEUTRAL = "#2a78d6", "#eb6834", "#8a8984"   # 大涨/做多 = 蓝，大跌/做空 = 橙
OUT = C.ARTIFACT_DIR / "charts"


def _style(ax, title):
    ax.set_facecolor(SURF)
    ax.grid(axis="y", color=GRID, lw=0.8)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(GRID)
    ax.tick_params(colors=INK2, labelsize=9)
    ax.set_title(title, loc="left", color=INK, fontsize=13, pad=10)


def _klines(sym):
    k = pd.read_csv(C.DATA_DIR / f"{sym}_{C.INTERVAL}.csv")
    k["time"] = pd.to_datetime(k.open_time, unit="ms")
    return k


def plot_labels(sym, start, end):
    k = _klines(sym)
    k = k[(k.time >= start) & (k.time <= end)]
    legs = pd.read_csv(C.DATA_DIR / f"big_moves_{sym}.csv", parse_dates=["start_time", "end_time"])
    legs = legs[legs.big & (legs.end_time >= start) & (legs.start_time <= end)]
    fig, ax = plt.subplots(figsize=(14, 5.5), facecolor=SURF)
    ax.plot(k.time, k.close, color=NEUTRAL, lw=1)
    for _, lg in legs.iterrows():
        col = UP if lg.direction == "up" else DOWN
        ax.axvspan(lg.start_time, lg.end_time, color=col, alpha=0.10, lw=0)
        ax.plot([lg.start_time, lg.end_time], [lg.start_price, lg.end_price], color=col, lw=2)
        # 开仓区：行情走完 ≤ ENTRY_ZONE_FRAC 的部分
        ez = lg.start_price + (lg.end_price - lg.start_price) * C.ENTRY_ZONE_FRAC
        ax.hlines(ez, lg.start_time, lg.end_time, color=col, lw=1, ls=(0, (2, 2)))
        sign = "+" if lg.direction == "up" else "−"
        ax.annotate(f"{sign}{lg.magnitude*100:.0f}%", (lg.end_time, lg.end_price), fontsize=8, color=INK2,
                    xytext=(0, 6 if lg.direction == "up" else -12), textcoords="offset points", ha="center")
    _style(ax, f"{sym} 大涨/大跌标注 {start} → {end}（蓝 = 大涨段，橙 = 大跌段，虚线 = 开仓区上限）")
    fig.tight_layout()
    p = OUT / f"labels_{sym}_{start}_{end}.png"
    fig.savefig(p, dpi=150); plt.close(fig)
    return p


def plot_trades(sym, start, end):
    k = _klines(sym)
    k = k[(k.time >= start) & (k.time <= end)]
    tr = pd.DataFrame(json.loads((C.ARTIFACT_DIR / "oos_trades.json").read_text()))
    for c in ("entry_time", "exit_time"):
        tr[c] = pd.to_datetime(tr[c], format="ISO8601")
    tr = tr[(tr.symbol == sym) & (tr.entry_time >= start) & (tr.entry_time <= end)]
    fig, ax = plt.subplots(figsize=(14, 5.5), facecolor=SURF)
    ax.plot(k.time, k.close, color=NEUTRAL, lw=1, zorder=1)
    for _, t in tr.iterrows():
        col = UP if t.side == 1 else DOWN
        ax.plot([t.entry_time, t.exit_time], [t.entry_price, t.exit_price], color=col, lw=2, zorder=2)
        ax.scatter([t.entry_time], [t.entry_price], marker="^" if t.side == 1 else "v", s=46,
                   color=col, edgecolor=SURF, lw=1.5, zorder=3)
        ax.scatter([t.exit_time], [t.exit_price], marker="o", s=22, color=SURF, edgecolor=col, lw=1.5, zorder=3)
    from matplotlib.lines import Line2D
    ax.legend(handles=[
        Line2D([], [], color=UP, marker="^", lw=2, label="做多（▲开仓 → ○平仓）"),
        Line2D([], [], color=DOWN, marker="v", lw=2, label="做空（▼开仓 → ○平仓）"),
    ], frameon=False, loc="upper left", fontsize=9, labelcolor=INK2)
    net = tr.net.sum() * 100
    _style(ax, f"{sym} 样本外交易 {start} → {end}：{len(tr)} 笔，逐笔净收益合计 {net:+.1f}%")
    fig.tight_layout()
    p = OUT / f"trades_{sym}_{start}_{end}.png"
    fig.savefig(p, dpi=150); plt.close(fig)
    return p


def plot_equity():
    tr = pd.DataFrame(json.loads((C.ARTIFACT_DIR / "oos_trades.json").read_text()))
    for c in ("entry_time", "exit_time"):
        tr[c] = pd.to_datetime(tr[c], format="ISO8601")
    n = len(C.SYMBOLS)
    # 策略：按平仓时刻累计（逐笔），买入持有：等权按小时
    eq = tr.sort_values("exit_time").set_index("exit_time").net.cumsum() / n * 100
    bh = []
    for s in C.SYMBOLS:
        k = _klines(s)
        k = k[(k.time >= C.TEST_START) & (k.time <= C.TEST_END)].set_index("time")
        bh.append(k.close / k.open.iloc[0] - 1)
    bh = pd.concat(bh, axis=1).ffill().fillna(0).mean(axis=1) * 100
    fig, ax = plt.subplots(figsize=(14, 5), facecolor=SURF)
    ax.axhline(0, color=GRID, lw=1)
    ax.plot(bh.index, bh.values, color=NEUTRAL, lw=1.5)
    ax.step(eq.index, eq.values, where="post", color=UP, lw=2)
    ax.annotate(f"策略 {eq.iloc[-1]:+.1f}%", (eq.index[-1], eq.iloc[-1]), xytext=(6, 0),
                textcoords="offset points", color=INK, fontsize=10, va="center")
    ax.annotate(f"等权买入持有 {bh.iloc[-1]:+.1f}%", (bh.index[-1], bh.iloc[-1]), xytext=(6, 0),
                textcoords="offset points", color=INK2, fontsize=10, va="center")
    ax.set_ylabel("累计收益（占初始资金 %）", color=INK2)
    ax.set_xlim(right=bh.index[-1] + pd.Timedelta(days=75))
    _style(ax, f"样本外 {C.TEST_START} → {C.TEST_END[:10]}：组合累计净收益（逐笔平仓计，含成本与资金费）")
    fig.tight_layout()
    p = OUT / "oos_equity.png"
    fig.savefig(p, dpi=150); plt.close(fig)
    return p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("kind", choices=["labels", "trades", "equity"])
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--start", default="2024-01-01")
    ap.add_argument("--end", default="2024-06-30")
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    if a.kind == "labels":
        print(plot_labels(a.symbol, a.start, a.end))
    elif a.kind == "trades":
        print(plot_trades(a.symbol, a.start, a.end))
    else:
        print(plot_equity())


if __name__ == "__main__":
    main()
