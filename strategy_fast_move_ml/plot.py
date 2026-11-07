"""可视化：急涨急跌事件分布、单个事件放大图（含模型开平仓点）、OOS 权益。

python plot.py events                         # 各币事件按持续时长 / 幅度的分布
python plot.py zoom --symbol SOLUSDT --at "2025-04-09 17:30" --hours 8   # 放大某段，标注事件与交易
python plot.py equity
输出到 artifacts/charts/
"""
from __future__ import annotations

import argparse

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402
from matplotlib import font_manager  # noqa: E402
from matplotlib.lines import Line2D  # noqa: E402

import config as C  # noqa: E402

FONT = C.ROOT.parent / "跟单" / "指定跟单" / "webui" / "NotoSansSC-Regular.ttf"
if FONT.exists():
    font_manager.fontManager.addfont(str(FONT))
    plt.rcParams["font.family"] = font_manager.FontProperties(fname=str(FONT)).get_name()
plt.rcParams["axes.unicode_minus"] = False
INK, INK2, GRID, SURF = "#0b0b0b", "#52514e", "#e4e3df", "#fcfcfb"
UP, DOWN, NEUTRAL = "#2a78d6", "#eb6834", "#8a8984"
OUT = C.ARTIFACT_DIR / "charts"


def _style(ax, title):
    ax.set_facecolor(SURF); ax.grid(axis="y", color=GRID, lw=0.8)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(GRID)
    ax.tick_params(colors=INK2, labelsize=9)
    ax.set_title(title, loc="left", color=INK, fontsize=12, pad=10)


def plot_events():
    bins = [0, 15, 30, 60, 120, 180, 360]
    labels = ["≤15分", "15–30分", "30–60分", "1–2时", "2–3时", "3–6时"]
    fig, axes = plt.subplots(1, 2, figsize=(14, 5), facecolor=SURF)
    width = 0.2
    for k, sym in enumerate(C.SYMBOLS):
        ev = pd.read_csv(C.DATA_DIR / f"fast_moves_{sym}.csv", parse_dates=["start_time"])
        ev = ev[ev.start_time < C.TEST_START]
        cnt = pd.cut(ev.minutes, bins, labels=labels).value_counts().reindex(labels)
        days = (ev.start_time.max() - ev.start_time.min()).days or 1
        x = [i + (k - 1.5) * width for i in range(len(labels))]
        col = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100"][k]
        axes[0].bar(x, cnt.values / days * 30, width=width * 0.9, color=col, label=sym)
        axes[1].scatter(ev.minutes, ev.magnitude * 100, s=6, color=col, alpha=0.35, lw=0, label=sym)
    axes[0].set_xticks(range(len(labels)), labels)
    axes[0].set_ylabel("每月事件数", color=INK2)
    axes[0].legend(frameon=False, fontsize=9, labelcolor=INK2)
    _style(axes[0], "急涨/急跌事件按持续时间分布（dev 2022–2024）")
    axes[1].set_xscale("log"); axes[1].set_xlabel("持续分钟（对数）", color=INK2)
    axes[1].set_ylabel("幅度 %", color=INK2)
    axes[1].legend(frameon=False, fontsize=9, labelcolor=INK2, markerscale=3)
    _style(axes[1], "每个事件的持续时间与幅度")
    fig.tight_layout()
    p = OUT / "fast_move_events.png"; fig.savefig(p, dpi=150); plt.close(fig)
    return p


def plot_zoom(sym, at, hours):
    t0 = pd.Timestamp(at) - pd.Timedelta(hours=hours / 2); t1 = pd.Timestamp(at) + pd.Timedelta(hours=hours / 2)
    k = pd.read_parquet(C.DATA_DIR / f"{sym}_1m.parquet", columns=["open_time", "close"])
    k["time"] = pd.to_datetime(k.open_time, unit="ms"); k = k[(k.time >= t0) & (k.time <= t1)]
    ev = pd.read_csv(C.DATA_DIR / f"fast_moves_{sym}.csv", parse_dates=["start_time", "end_time"])
    ev = ev[(ev.end_time >= t0) & (ev.start_time <= t1)]
    fig, ax = plt.subplots(figsize=(14, 5), facecolor=SURF)
    ax.plot(k.time, k.close, color=NEUTRAL, lw=1)
    for _, e in ev.iterrows():
        col = UP if e.direction == "up" else DOWN
        ax.axvspan(max(e.start_time, t0), min(e.end_time, t1), color=col, alpha=0.12, lw=0)
        if e.end_time > t1:
            continue
        ax.annotate(f"{'+' if e.direction == 'up' else '−'}{e.magnitude * 100:.1f}% / {int(e.minutes)}分",
                    (e.end_time, e.end_price), fontsize=9, color=INK2, xytext=(4, 0), textcoords="offset points")
    tp = C.ARTIFACT_DIR / "oos_trades.parquet"
    shown = False
    if tp.exists():
        tr = pd.read_parquet(tp)
        tr = tr[(tr.symbol == sym) & (tr.entry_time >= t0) & (tr.entry_time <= t1)]
        for _, t in tr.iterrows():
            shown = True
            col = UP if t.side == 1 else DOWN
            ax.plot([t.entry_time, t.exit_time], [t.entry_price, t.exit_price], color=col, lw=2)
            ax.scatter([t.entry_time], [t.entry_price], marker="^" if t.side == 1 else "v", s=50, color=col,
                       edgecolor=SURF, lw=1.5, zorder=3)
            ax.scatter([t.exit_time], [t.exit_price], marker="o", s=24, color=SURF, edgecolor=col, lw=1.5, zorder=3)
    if shown:
        ax.legend(handles=[Line2D([], [], color=UP, marker="^", lw=2, label="做多 ▲开 → ○平"),
                           Line2D([], [], color=DOWN, marker="v", lw=2, label="做空 ▼开 → ○平")],
                  frameon=False, loc="upper left", fontsize=9, labelcolor=INK2)
    ax.set_xlim(t0, t1)
    _style(ax, f"{sym} {t0:%Y-%m-%d %H:%M} → {t1:%m-%d %H:%M} UTC（蓝底 = 标注的急涨，橙底 = 急跌）")
    fig.tight_layout()
    p = OUT / f"zoom_{sym}_{pd.Timestamp(at):%Y%m%d_%H%M}.png"; fig.savefig(p, dpi=150); plt.close(fig)
    return p


def plot_equity():
    tr = pd.read_parquet(C.ARTIFACT_DIR / "oos_trades.parquet").sort_values("exit_time")
    eq = tr.set_index("exit_time").net.cumsum() / len(C.SYMBOLS) * 100
    fig, ax = plt.subplots(figsize=(14, 5), facecolor=SURF)
    ax.axhline(0, color=GRID, lw=1)
    ax.plot(eq.index, eq.values, color=UP, lw=1.8)
    ax.annotate(f"{eq.iloc[-1]:+.1f}%", (eq.index[-1], eq.iloc[-1]), xytext=(6, 0), textcoords="offset points",
                color=INK, fontsize=10, va="center")
    ax.set_ylabel("累计净收益（占初始资金 %）", color=INK2)
    _style(ax, f"样本外 {C.TEST_START} → {C.TEST_END[:10]}：组合累计净收益（含手续费、滑点、资金费）")
    fig.tight_layout()
    p = OUT / "oos_equity.png"; fig.savefig(p, dpi=150); plt.close(fig)
    return p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("kind", choices=["events", "zoom", "equity"])
    ap.add_argument("--symbol", default="BTCUSDT"); ap.add_argument("--at"); ap.add_argument("--hours", type=float, default=8)
    a = ap.parse_args(); OUT.mkdir(parents=True, exist_ok=True)
    print({"events": plot_events, "equity": plot_equity}.get(a.kind, lambda: plot_zoom(a.symbol, a.at, a.hours))())


if __name__ == "__main__":
    main()
