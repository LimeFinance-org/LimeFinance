from pathlib import Path
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.gridspec import GridSpec
from matplotlib.patches import FancyBboxPatch
import numpy as np
import pandas as pd

# Configure crisp Chinese + numeric typography on pure white theme
plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "Segoe UI", "Arial"]
plt.rcParams["axes.unicode_minus"] = False
plt.rcParams["figure.facecolor"] = "#FFFFFF"
plt.rcParams["axes.facecolor"] = "#FFFFFF"
plt.rcParams["savefig.facecolor"] = "#FFFFFF"


def render_v5_visualizations():
    v5_out = Path(r"C:\Users\baby\Desktop\LimeFinance\V5\outputs")
    ws_out = Path(r"C:\Users\baby\Desktop\LimeFinance\outputs")
    art_dir = Path(r"C:\Users\baby\.gemini\antigravity\brain\15a4c872-8d95-4a08-9637-c88fafc43d25")

    csv_path = v5_out / "trades_v5_sidak_sprint_oos.csv"
    df = pd.read_csv(csv_path).sort_values("tradeNo").reset_index(drop=True)

    n_trades = len(df)
    x_idx = np.arange(0, n_trades + 1)
    bal_arr = np.r_[100.0, df["balanceAfterUsd"].values.astype(float)]
    margin_arr = np.r_[0.0, df["isolatedMargin"].values.astype(float)]
    pnl_arr = df["netPnlUsd"].values.astype(float)
    syms_short = [s.replace("USDT", "") for s in df["symbol"].values]

    # Colors (Modern Clean White Financial Palette)
    BG_WHITE = "#FFFFFF"
    CARD_BG = "#F8FAFC"
    CARD_BORDER = "#E2E8F0"
    TEXT_MAIN = "#0F172A"
    TEXT_SUB = "#475569"
    TEXT_MUTED = "#64748B"
    INDIGO = "#2563EB"
    INDIGO_FILL = "#DBEAFE"
    GREEN = "#059669"
    GREEN_BG = "#ECFDF5"
    RED = "#E11D48"
    RED_BG = "#FFF1F2"
    AMBER = "#D97706"
    GOLD_BG = "#FEF3C7"
    GRID_LINE = "#E2E8F0"

    # =========================================================================
    # IMAGE 1: Full Executive Poster (Curves + Symbol Ranking + All 67 Trades!)
    # =========================================================================
    fig = plt.figure(figsize=(22, 29), dpi=220, facecolor=BG_WHITE)
    gs = GridSpec(
        4, 2,
        figure=fig,
        height_ratios=[0.135, 0.255, 0.205, 0.405],
        width_ratios=[1.15, 0.85],
        hspace=0.22,
        wspace=0.14,
        left=0.04, right=0.96, top=0.965, bottom=0.025,
    )

    # --- SECTION 0: Title & 6 KPI Summary Cards ---
    ax_hdr = fig.add_subplot(gs[0, :])
    ax_hdr.set_axis_off()
    ax_hdr.set_xlim(0, 1)
    ax_hdr.set_ylim(0, 1)

    ax_hdr.text(
        0.0, 0.88,
        "LimeFinance V5 — 100 USDT 到 1,723.16 USDT 逐笔复利全景图（2026.10.01 – 12.17 纯样本外盲测）",
        fontsize=21, fontweight="bold", color=TEXT_MAIN, va="top", ha="left",
    )
    ax_hdr.text(
        0.0, 0.65,
        "风控与成本硬约束：10月1日 100.00 U 归零起步  |  固定 20x 逐仓物理隔离（浮盈锁死不透支） |  双边 0.15% 手续费滑点硬扣除  |  6.5h 防泄漏隔离带 + t+1 开盘成交  |  全程 0 强平",
        fontsize=11.5, color=TEXT_SUB, va="top", ha="left",
    )

    kpis = [
        ("初始本金 → 期末总净值", "100.00 → 1,723.16 U", "净赚 +1,623.16 U (+1623.2%)", INDIGO),
        ("真实净胜率 / 盈亏因子", "73.13% (49胜 18负)", "盈亏因子 PF = 3.72 | 夏普 6.72", GREEN),
        ("最大回撤 / 强平次数", "-32.17%  |  0 强平", "全程最低闲置可用现金 6.81 U", TEXT_MAIN),
        ("三个月逐月净利（全月盈利）", "10月 +6U | 11月 +333U", "12月(至17日) +1,283.8 U (胜率84.2%)", GREEN),
        ("复利核心放大器（20x逐仓）", "单槽保证金 35U → 622U", "随总本金水涨船高，同跌幅利润放大18倍", AMBER),
        ("持仓周期与半凯利对照", "中位数 85 分钟 (上限6h)", "14笔45分钟内极速止盈 | 半凯利 1,096.3 U", INDIGO),
    ]
    n_k = len(kpis)
    gap = 0.012
    w_k = (1.0 - gap * (n_k - 1)) / n_k
    for i, (k_title, k_val, k_sub, k_col) in enumerate(kpis):
        x0 = i * (w_k + gap)
        rect = FancyBboxPatch(
            (x0, 0.03), w_k, 0.46,
            boxstyle="round,pad=0.012,rounding_size=0.02",
            facecolor=CARD_BG, edgecolor=CARD_BORDER, linewidth=1.2,
        )
        ax_hdr.add_patch(rect)
        ax_hdr.text(x0 + 0.012, 0.42, k_title, fontsize=9.8, color=TEXT_MUTED, va="top", ha="left")
        ax_hdr.text(x0 + 0.012, 0.27, k_val, fontsize=13.2, fontweight="bold", color=k_col, va="top", ha="left")
        ax_hdr.text(x0 + 0.012, 0.11, k_sub, fontsize=8.8, color=TEXT_SUB, va="top", ha="left")

    # --- SECTION 1: Stepwise 67-Trade Compounding Curve + Margin Ribbon ---
    ax_curve = fig.add_subplot(gs[1, :])
    ax_curve.set_facecolor(BG_WHITE)
    ax_curve.grid(True, linestyle="--", linewidth=0.8, color=GRID_LINE, alpha=0.85, zorder=0)

    # Shaded area & step-connected compounding line
    ax_curve.fill_between(x_idx, 100.0, bal_arr, color=INDIGO_FILL, alpha=0.42, zorder=1)
    ax_curve.plot(x_idx, bal_arr, color=INDIGO, linewidth=2.6, label="平仓后账户总净值 (USDT)", zorder=3)

    # Plot isolated margin bars at bottom to show HOW compounding scales position size!
    ax_curve.bar(
        np.arange(1, n_trades + 1), margin_arr[1:], width=0.62,
        color="#F59E0B", alpha=0.28, edgecolor="#D97706", linewidth=0.7,
        label="当笔投入的单槽逐仓保证金 (USDT，随本金复利自动放大)", zorder=2,
    )

    # Win / Loss dots on the curve
    win_m = pnl_arr > 0
    loss_m = ~win_m
    tx = np.arange(1, n_trades + 1)
    ax_curve.scatter(tx[win_m], bal_arr[1:][win_m], color=GREEN, s=46, edgecolors=BG_WHITE, linewidths=0.9, zorder=4, label="盈利平仓单 (49笔)")
    ax_curve.scatter(tx[loss_m], bal_arr[1:][loss_m], color=RED, s=50, edgecolors=BG_WHITE, linewidths=0.9, zorder=4, label="硬止损/时间离场亏损单 (18笔)")
    ax_curve.scatter([0], [100.0], color=TEXT_MAIN, s=65, zorder=5)

    # Horizontal milestone reference lines
    for m_lvl in (100, 200, 400, 800, 1200, 1600):
        ax_curve.axhline(m_lvl, color="#CBD5E1", linestyle=":", linewidth=0.8, zorder=0)

    # Staggered non-overlapping milestone callout annotations
    milestones = [
        (0, "起点 10-01\n100.0 U", (-5, 38), TEXT_MAIN, "#F1F5F9"),
        (12, "#12 AMD (10-29)\n10月收官 106.1 U", (-22, 46), INDIGO, "#EFF6FF"),
        (20, "#20 AVGO +23.6U\n顺势连胜至 155.4 U", (-30, 48), GREEN, GREEN_BG),
        (31, "#31 COIN (11-13)\n破200关口 → 205.4 U", (-38, 52), INDIGO, "#EFF6FF"),
        (35, "#35 COIN (11-18)\n破300关口 → 316.1 U", (-35, 52), INDIGO, "#EFF6FF"),
        (47, "#47 MSTR +58.2U\n12-01 站稳 411.6 U", (-42, 48), GREEN, GREEN_BG),
        (52, "#52 MSTR +123.4U\n12-04 跳上 603.6 U", (-48, 48), GREEN, GREEN_BG),
        (56, "#56 MSTR (12-08)\n冲破800 → 803.9 U", (-55, 44), INDIGO, "#EFF6FF"),
        (57, "#57 RKLB 硬止损\n-173.2U → 630.7 U\n(逐仓隔离保住本金)", (12, -58), RED, RED_BG),
        (62, "#62 NVDA +132.1U\n12-11 破千 1,035.4 U", (-112, 18), GREEN, GREEN_BG),
        (63, "#63 AMD +236.1U\n12-11 跃升 1,271.5 U", (-122, 24), GREEN, GREEN_BG),
        (65, "#65 HOOD +129.0U\n12-15 达 1,575.4 U", (-138, -2), GREEN, GREEN_BG),
        (66, "#66 BE 硬止损\n-222.6U → 1,352.8 U", (-18, -58), RED, RED_BG),
        (67, "#67 MSTR 空单 +370.3U\n12-16 终值 1,723.16 U", (-126, 20), INDIGO, GOLD_BG),
    ]
    for idx_m, txt, offset, col, bg_c in milestones:
        yv = bal_arr[idx_m]
        ax_curve.annotate(
            txt,
            xy=(idx_m, yv),
            xytext=offset,
            textcoords="offset points",
            fontsize=8.7,
            fontweight="bold",
            color=col,
            bbox=dict(boxstyle="round,pad=0.32", facecolor=bg_c, edgecolor=col, linewidth=0.9, alpha=0.96),
            arrowprops=dict(arrowstyle="->", color=col, lw=1.0, connectionstyle="arc3,rad=0.12"),
            zorder=6,
        )

    tick_pos = [0, 5, 10, 15, 20, 25, 31, 35, 40, 47, 52, 56, 60, 63, 67]
    tick_lbls = ["起点\n10-01"] + [
        f"#{k}\n{df.loc[k-1, 'entryTimeBeijing'][5:10]}\n{syms_short[k-1]}" for k in tick_pos[1:]
    ]
    ax_curve.set_xticks(tick_pos)
    ax_curve.set_xticklabels(tick_lbls, fontsize=8.6, color=TEXT_SUB)
    ax_curve.set_xlim(-1.0, n_trades + 1.8)
    ax_curve.set_ylim(0, 1985)
    ax_curve.set_ylabel("账户总净值 / 单槽保证金 (USDT)", fontsize=11, fontweight="bold", color=TEXT_MAIN)
    ax_curve.set_title(
        "① 账户复利滚雪球路径（100 U → 1,723.16 U）：总净值爬升阶梯 vs 每单实际投入的 20x 逐仓保证金",
        fontsize=13.5, fontweight="bold", color=TEXT_MAIN, loc="left", pad=10,
    )
    ax_curve.legend(loc="upper left", frameon=True, facecolor=BG_WHITE, edgecolor=CARD_BORDER, fontsize=9.5, ncol=2)
    for sp in ("top", "right"):
        ax_curve.spines[sp].set_visible(False)
    ax_curve.spines["left"].set_color("#CBD5E1")
    ax_curve.spines["bottom"].set_color("#CBD5E1")

    # --- SECTION 2 LEFT: Per-Trade Net USD PnL Bar Chart (#1..#67) ---
    ax_pnl = fig.add_subplot(gs[2, 0])
    ax_pnl.set_facecolor(BG_WHITE)
    ax_pnl.grid(True, axis="y", linestyle="--", linewidth=0.7, color=GRID_LINE, alpha=0.85, zorder=0)
    bar_cols = [GREEN if v > 0 else RED for v in pnl_arr]
    ax_pnl.bar(tx, pnl_arr, color=bar_cols, width=0.72, alpha=0.90, zorder=3)
    ax_pnl.axhline(0, color=TEXT_MAIN, linewidth=0.9, zorder=2)

    # Label key non-adjacent single-trade PnL bars cleanly without horizontal collision
    highlight_bars = {33, 40, 47, 52, 54, 57, 58, 62, 63, 64, 66, 67}
    stagger_up = {54: 18, 63: 18, 67: 8}
    for k_i in range(n_trades):
        t_num = k_i + 1
        if t_num not in highlight_bars:
            continue
        pv = pnl_arr[k_i]
        va_align = "bottom" if pv > 0 else "top"
        y_pad = (6 + stagger_up.get(t_num, 0)) if pv > 0 else -6
        ax_pnl.text(
            t_num, pv + y_pad,
            f"{syms_short[k_i]}\n{pv:+.0f}",
            fontsize=7.2, fontweight="bold",
            color=GREEN if pv > 0 else RED,
            ha="center", va=va_align,
        )

    ax_pnl.set_xlim(0, n_trades + 2.0)
    ax_pnl.set_ylim(-275, 445)
    ax_pnl.set_xlabel("交易笔数序号 (#1 → #67，前期本金小单笔盈亏 ±5~25U，后期复利底盘大单笔盈亏 +100~+370U)", fontsize=9.5, color=TEXT_SUB)
    ax_pnl.set_ylabel("单笔净盈亏 (USDT)", fontsize=10.5, fontweight="bold", color=TEXT_MAIN)
    ax_pnl.set_title("② 逐笔净盈亏瀑布图（直观展示复利后期单笔美金收益的指数放大效应）", fontsize=12.5, fontweight="bold", color=TEXT_MAIN, loc="left", pad=8)
    for sp in ("top", "right"):
        ax_pnl.spines[sp].set_visible(False)
    ax_pnl.spines["left"].set_color("#CBD5E1")
    ax_pnl.spines["bottom"].set_color("#CBD5E1")

    # --- SECTION 2 RIGHT: Profit Contribution & Win/Loss Count by Symbol ---
    ax_sym = fig.add_subplot(gs[2, 1])
    ax_sym.set_facecolor(BG_WHITE)
    ax_sym.grid(True, axis="x", linestyle="--", linewidth=0.7, color=GRID_LINE, alpha=0.85, zorder=0)

    sym_grp = df.groupby("symbol").agg(
        total_pnl=("netPnlUsd", "sum"),
        trades=("netPnlUsd", "count"),
        wins=("netPnlUsd", lambda s: int((s > 0).sum())),
    ).sort_values("total_pnl", ascending=True)

    y_pos = np.arange(len(sym_grp))
    s_vals = sym_grp["total_pnl"].values
    s_cols = [GREEN if v >= 0 else RED for v in s_vals]
    s_names = [
        f"{idx.replace('USDT','')} ({int(r['wins'])}胜{int(r['trades']-r['wins'])}负)"
        for idx, r in sym_grp.iterrows()
    ]
    ax_sym.barh(y_pos, s_vals, color=s_cols, height=0.68, alpha=0.90, zorder=3)
    ax_sym.axvline(0, color=TEXT_MAIN, linewidth=0.9, zorder=2)

    for yi, val in enumerate(s_vals):
        if val >= 0:
            ax_sym.text(val + 10, yi, f"+{val:.1f} U", va="center", ha="left", fontsize=8.3, fontweight="bold", color=GREEN)
        else:
            ax_sym.text(val - 10, yi, f"{val:.1f} U", va="center", ha="right", fontsize=8.3, fontweight="bold", color=RED)

    ax_sym.set_yticks(y_pos)
    ax_sym.set_yticklabels(s_names, fontsize=8.6, color=TEXT_MAIN, fontweight="bold")
    ax_sym.set_xlim(-335, 965)
    ax_sym.set_xlabel("累计贡献净盈亏 (USDT)", fontsize=9.5, color=TEXT_SUB)
    ax_sym.set_title(f"③ 开了哪些币？{len(sym_grp)} 个成交合约总净利贡献与胜负榜", fontsize=12.5, fontweight="bold", color=TEXT_MAIN, loc="left", pad=8)
    for sp in ("top", "right"):
        ax_sym.spines[sp].set_visible(False)
    ax_sym.spines["left"].set_color("#CBD5E1")
    ax_sym.spines["bottom"].set_color("#CBD5E1")

    # --- SECTION 3 (BOTTOM): Complete 67-Trade Two-Column Chronological Ledger ---
    milestone_nos = {12, 31, 35, 47, 52, 56, 62, 63, 67}
    col_headers = ["#", "开仓(北京时间)", "合约", "方向", "开仓→平仓价", "涨跌幅", "逐仓本金", "本单净利", "累计总净值"]
    col_x = [0.008, 0.052, 0.245, 0.345, 0.415, 0.615, 0.708, 0.808, 0.908]

    for half_idx, (start_i, end_i, sub_title) in enumerate([
        (0, 34, "④ 全部 67 笔复利流水总表（上半场 #01 – #34：100.00 U → 298.83 U 筑底翻三倍阶段）"),
        (34, 67, "⑤ 全部 67 笔复利流水总表（下半场 #35 – #67：298.83 U → 1,723.16 U 复利加速爆发阶段）"),
    ]):
        ax_tbl = fig.add_subplot(gs[3, half_idx])
        ax_tbl.set_axis_off()
        ax_tbl.set_xlim(0, 1)
        ax_tbl.set_ylim(0, 36.2)

        ax_tbl.text(0.0, 35.8, sub_title, fontsize=11.5, fontweight="bold", color=TEXT_MAIN, va="top", ha="left")

        # Table header bar
        hdr_rect = FancyBboxPatch((0.0, 33.8), 1.0, 1.15, boxstyle=" square,pad=0", facecolor="#1E293B", edgecolor="none")
        ax_tbl.add_patch(hdr_rect)
        for cx, ch in zip(col_x, col_headers):
            ax_tbl.text(cx, 34.37, ch, fontsize=8.5, fontweight="bold", color="#FFFFFF", va="center", ha="left")

        sub_df = df.iloc[start_i:end_i]
        for row_k, (_, r) in enumerate(sub_df.iterrows()):
            y_top = 32.8 - row_k * 0.98
            t_no = int(r["tradeNo"])
            pnl_v = float(r["netPnlUsd"])
            is_win = pnl_v > 0

            if t_no in milestone_nos:
                row_bg = GOLD_BG
            elif row_k % 2 == 0:
                row_bg = "#F8FAFC"
            else:
                row_bg = "#FFFFFF"

            r_patch = FancyBboxPatch((0.0, y_top), 1.0, 0.94, boxstyle="square,pad=0", facecolor=row_bg, edgecolor="#E2E8F0", linewidth=0.35)
            ax_tbl.add_patch(r_patch)

            sym_clean = str(r["symbol"]).replace("USDT", "")
            side_cn = "做空" if r["side"] == "SHORT" else "做多"
            side_col = "#0369A1" if r["side"] == "SHORT" else "#7C3AED"
            bjt_short = str(r["entryTimeBeijing"])[5:16]
            ep, xp = float(r["entryPrice"]), float(r["exitPrice"])
            px_str = f"{ep:.2f}→{xp:.2f}" if ep < 1000 else f"{ep:.0f}→{xp:.0f}"
            mv_str = f"{float(r['grossRetPct']):+.2f}%"
            mg_str = f"{float(r['isolatedMargin']):.1f}U"
            pnl_str = f"{pnl_v:+.2f}U"
            bal_str = f"{float(r['balanceAfterUsd']):.2f}U"
            pnl_col = GREEN if is_win else RED

            yc = y_top + 0.46
            fw = "bold" if (t_no in milestone_nos or abs(pnl_v) >= 50) else "normal"
            ax_tbl.text(col_x[0], yc, f"{t_no:02d}", fontsize=8.0, fontweight=fw, color=TEXT_MUTED, va="center")
            ax_tbl.text(col_x[1], yc, bjt_short, fontsize=8.0, color=TEXT_SUB, va="center")
            ax_tbl.text(col_x[2], yc, sym_clean, fontsize=8.2, fontweight="bold", color=TEXT_MAIN, va="center")
            ax_tbl.text(col_x[3], yc, side_cn, fontsize=8.0, fontweight="bold", color=side_col, va="center")
            ax_tbl.text(col_x[4], yc, px_str, fontsize=7.9, color=TEXT_SUB, va="center")
            ax_tbl.text(col_x[5], yc, mv_str, fontsize=8.0, color=pnl_col, va="center")
            ax_tbl.text(col_x[6], yc, mg_str, fontsize=8.0, color=AMBER, va="center")
            ax_tbl.text(col_x[7], yc, pnl_str, fontsize=8.1, fontweight="bold", color=pnl_col, va="center")
            ax_tbl.text(col_x[8], yc, bal_str, fontsize=8.3, fontweight="bold", color=INDIGO if t_no in milestone_nos else TEXT_MAIN, va="center")

    poster_targets = [
        v5_out / "V5_100到1723复利全景图.png",
        v5_out / "equity_curve_v5.png",
        ws_out / "V5_100到1723复利全景图.png",
        art_dir / "V5_100到1723复利全景图.png",
    ]
    for pt in poster_targets:
        pt.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(pt, dpi=220, facecolor=BG_WHITE)
    plt.close(fig)
    print("Saved high-res white-background V5 compounding poster to:", [str(p) for p in poster_targets])


if __name__ == "__main__":
    render_v5_visualizations()
