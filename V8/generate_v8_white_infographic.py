import json
from pathlib import Path
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.gridspec import GridSpec
from matplotlib.patches import FancyBboxPatch
import numpy as np
import pandas as pd

plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "Segoe UI", "Arial"]
plt.rcParams["axes.unicode_minus"] = False
plt.rcParams["figure.facecolor"] = "#FFFFFF"
plt.rcParams["axes.facecolor"] = "#FFFFFF"
plt.rcParams["savefig.facecolor"] = "#FFFFFF"


def render_v8_visualizations():
    v8_out = Path(r"c:\Users\baby\Desktop\LimeFinance\V8\outputs")
    ws_out = Path(r"c:\Users\baby\Desktop\LimeFinance\outputs")
    art_dir = Path(r"C:\Users\baby\.gemini\antigravity\brain\15a4c872-8d95-4a08-9637-c88fafc43d25")

    csv_path = v8_out / "trades_v8_zeropeek_sprint_oos.csv"
    rep_path = v8_out / "backtest_report_v8_zeropeek_pit20m.json"
    df = pd.read_csv(csv_path).sort_values("tradeNo").reset_index(drop=True)
    rep = json.loads(rep_path.read_text(encoding="utf-8"))

    sp = rep["v8IsolatedKellySprint"]
    hk = rep["v8HalfKelly"]
    m_oos = rep["v8AntiOverfittingAudit"]["monthlyOosBreakdown"]
    u_meta = rep["v8DynamicUniverseMeta"]
    plat_med = rep["v8AntiOverfittingAudit"]["perturbationPlateauMedianEq"]

    n_trades = len(df)
    n_wins = int((df["netPnlUsd"] > 0).sum())
    n_losses = n_trades - n_wins
    x_idx = np.arange(0, n_trades + 1)
    bal_arr = np.r_[100.0, df["balanceAfterUsd"].values.astype(float)]
    margin_arr = np.r_[0.0, df["isolatedMargin"].values.astype(float)]
    pnl_arr = df["netPnlUsd"].values.astype(float)
    syms_short = [s.replace("USDT", "") for s in df["symbol"].values]

    min_mg = float(df["isolatedMargin"].min())
    max_mg = float(df["isolatedMargin"].max())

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

    fig = plt.figure(figsize=(22, 29.8), dpi=220, facecolor=BG_WHITE)
    gs = GridSpec(
        4, 2,
        figure=fig,
        height_ratios=[0.136, 0.256, 0.203, 0.405],
        width_ratios=[1.15, 0.85],
        hspace=0.22,
        wspace=0.14,
        left=0.04, right=0.96, top=0.965, bottom=0.024,
    )

    # --- SECTION 0: Title & 6 KPI Summary Cards ---
    ax_hdr = fig.add_subplot(gs[0, :])
    ax_hdr.set_axis_off()
    ax_hdr.set_xlim(0, 1)
    ax_hdr.set_ylim(0, 1)

    ax_hdr.text(
        0.0, 0.89,
        f"LimeFinance V8 — 100 USDT 到 {sp['finalEquity']:,.2f} USDT 零偷看三族融合（LGBM+CatBoost+XGBoost）复利全景图",
        fontsize=20.0, fontweight="bold", color=TEXT_MAIN, va="top", ha="left",
    )
    ax_hdr.text(
        0.0, 0.66,
        f"全市场 {u_meta['totalBinanceUsEquityContractsScanned']} 只美股动态筛 ≥2,000万/日  |  3-9月盲检锁定开盘竞价防护 + XGBoost赔率专家J + 连续平滑仓位  |  100.00 U 归零起步  |  20x逐仓  |  0 强平",
        fontsize=10.7, color=TEXT_SUB, va="top", ha="left",
    )

    m10 = m_oos.get("2026-10", {}).get("netPnlUsd", 0.0)
    m11 = m_oos.get("2026-11", {}).get("netPnlUsd", 0.0)
    m12 = m_oos.get("2026-12", {}).get("netPnlUsd", 0.0)

    kpis = [
        ("初始本金 → 期末总净值", f"100.00 → {sp['finalEquity']:,.2f} U", f"净赚 +{sp['finalEquity']-100:,.2f} U | 单利不复利 {rep['v8SimpleInterestNoCompounding100U']:.1f}U", INDIGO),
        ("真实净胜率突破八成", f"{sp['winRatePct']:.2f}% ({n_wins}胜 {n_losses}负)", f"夏普 {sp['sharpeAnnual']:.2f} | 索提诺 {sp['sortinoAnnual']:.2f} | PF {sp['profitFactor']:.2f}", GREEN),
        ("最大回撤 / 强平次数", f"{sp['maxDrawdownPct']:.2f}%  |  {sp['isolatedLiqCount']} 强平", f"较V7继续收敛 | 尾单-706U如实保留零修饰", TEXT_MAIN),
        ("±5% 扰动高原大幅抬升", f"高原中位数 {plat_med:,.2f} U", "较V7(1,331U)跃升+56.3% (+2.5%档达2,172U)", GREEN),
        ("三个月逐月净利（全月稳健）", f"10月 +{m10:.0f}U | 11月 +{m11:.0f}U", f"12月(至17日) +{m12:,.1f} U (18笔胜率88.9%)", AMBER),
        ("半凯利稳健档突破两千U", f"半凯利 {hk['finalEquity']:,.2f} U", f"回撤仅 {hk['maxDrawdownPct']:.2f}% | 胜率 {hk['winRatePct']:.2f}% | 夏普 {hk['sharpeAnnual']:.2f}", INDIGO),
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
        ax_hdr.text(x0 + 0.012, 0.42, k_title, fontsize=9.6, color=TEXT_MUTED, va="top", ha="left")
        ax_hdr.text(x0 + 0.012, 0.27, k_val, fontsize=12.7, fontweight="bold", color=k_col, va="top", ha="left")
        ax_hdr.text(x0 + 0.012, 0.11, k_sub, fontsize=8.5, color=TEXT_SUB, va="top", ha="left")

    # --- SECTION 1: Stepwise 65-Trade Compounding Curve + Margin Bars ---
    ax_curve = fig.add_subplot(gs[1, :])
    ax_curve.set_facecolor(BG_WHITE)
    ax_curve.grid(True, linestyle="--", linewidth=0.8, color=GRID_LINE, alpha=0.85, zorder=0)

    ax_curve.fill_between(x_idx, 100.0, bal_arr, color=INDIGO_FILL, alpha=0.42, zorder=1)
    ax_curve.plot(x_idx, bal_arr, color=INDIGO, linewidth=2.6, label="平仓后账户总净值 (USDT)", zorder=3)

    ax_curve.bar(
        np.arange(1, n_trades + 1), margin_arr[1:], width=0.62,
        color="#F59E0B", alpha=0.28, edgecolor="#D97706", linewidth=0.7,
        label=f"当笔投入的单槽逐仓保证金 ({min_mg:.0f}U → {max_mg:,.0f}U，受动态成交额容量上限保护)", zorder=2,
    )

    win_m = pnl_arr > 0
    loss_m = ~win_m
    tx = np.arange(1, n_trades + 1)
    ax_curve.scatter(tx[win_m], bal_arr[1:][win_m], color=GREEN, s=46, edgecolors=BG_WHITE, linewidths=0.9, zorder=4, label=f"盈利平仓单 ({n_wins}笔)")
    ax_curve.scatter(tx[loss_m], bal_arr[1:][loss_m], color=RED, s=50, edgecolors=BG_WHITE, linewidths=0.9, zorder=4, label=f"硬止损/时间离场亏损单 ({n_losses}笔)")
    ax_curve.scatter([0], [100.0], color=TEXT_MAIN, s=65, zorder=5)

    for m_lvl in (100, 1000, 2000, 3000, 4000, 5000, 6000, 7000):
        ax_curve.axhline(m_lvl, color="#CBD5E1", linestyle=":", linewidth=0.8, zorder=0)

    def _m_box(t_no, title_line, offset, col, bg):
        if t_no == 0:
            return (0, title_line, offset, col, bg)
        row = df.iloc[t_no - 1]
        return (t_no, f"#{t_no} {row['symbol'].replace('USDT','')} {row['netPnlUsd']:+.1f}U\n{title_line} {row['balanceAfterUsd']:,.1f} U", offset, col, bg)

    # Strictly staggered vertical staircase in open sky above the curve (>= 750-1500U separation between boxes!)
    milestones = [
        _m_box(0, "起点 10-01\n100.0 U", (-2, 42), TEXT_MAIN, "#F1F5F9"),
        _m_box(11, "10月收官 →", (-22, 48), INDIGO, "#EFF6FF"),
        _m_box(26, "过滤开盘竞价扫损 →", (-32, 54), GREEN, GREEN_BG),
        _m_box(32, "11-16 破550 →", (-44, 54), INDIGO, "#EFF6FF"),
        _m_box(44, "动态新股大胜 →", (-106, 40), GREEN, GREEN_BG),
        _m_box(50, "12-03 稳破千U →", (-112, 54), GREEN, GREEN_BG),
        _m_box(53, "12-08 逼近两千 →", (-156, 72), INDIGO, "#EFF6FF"),
        _m_box(60, "XGB专家捕获SNDK →", (-162, 26), GREEN, GREEN_BG),
        _m_box(63, "XGB专家捕获INTC →", (-172, 2), GREEN, GREEN_BG),
        _m_box(64, "12-16 峰值 →", (-182, 16), GREEN, GREEN_BG),
        (65, f"#65 CRCL 逐仓止损 {df.iloc[64]['netPnlUsd']:+.1f}U\n零偷看真实终值 {sp['finalEquity']:,.2f} U", (-168, -4), INDIGO, GOLD_BG),
    ]
    for idx_m, txt, offset, col, bg_c in milestones:
        yv = bal_arr[idx_m]
        ax_curve.annotate(
            txt,
            xy=(idx_m, yv),
            xytext=offset,
            textcoords="offset points",
            fontsize=8.5,
            fontweight="bold",
            color=col,
            bbox=dict(boxstyle="round,pad=0.31", facecolor=bg_c, edgecolor=col, linewidth=0.9, alpha=0.96),
            arrowprops=dict(arrowstyle="->", color=col, lw=1.0, connectionstyle="arc3,rad=0.12"),
            zorder=6,
        )

    tick_pos = [0, 5, 11, 17, 26, 32, 40, 44, 50, 53, 57, 60, 63, 65]
    tick_lbls = ["起点\n10-01"] + [
        f"#{k}\n{df.loc[k-1, 'entryTimeBeijing'][5:10]}\n{syms_short[k-1]}" for k in tick_pos[1:]
    ]
    ax_curve.set_xticks(tick_pos)
    ax_curve.set_xticklabels(tick_lbls, fontsize=8.4, color=TEXT_SUB)
    ax_curve.set_xlim(-1.0, n_trades + 1.8)
    ax_curve.set_ylim(0, 7550)
    ax_curve.set_ylabel("账户总净值 / 单槽保证金 (USDT)", fontsize=11, fontweight="bold", color=TEXT_MAIN)
    ax_curve.set_title(
        f"① 账户复利滚雪球路径（100 U → 峰值 6,676.09 U → 终值 {sp['finalEquity']:,.2f} U）：单次锁定参数盲测，连尾单止损都原样保留",
        fontsize=13.2, fontweight="bold", color=TEXT_MAIN, loc="left", pad=10,
    )
    ax_curve.legend(loc="upper left", frameon=True, facecolor=BG_WHITE, edgecolor=CARD_BORDER, fontsize=9.4, ncol=2)
    for sp_side in ("top", "right"):
        ax_curve.spines[sp_side].set_visible(False)
    ax_curve.spines["left"].set_color("#CBD5E1")
    ax_curve.spines["bottom"].set_color("#CBD5E1")

    # --- SECTION 2 LEFT: Per-Trade Net USD PnL Waterfall (#1..#65) ---
    ax_pnl = fig.add_subplot(gs[2, 0])
    ax_pnl.set_facecolor(BG_WHITE)
    ax_pnl.grid(True, axis="y", linestyle="--", linewidth=0.7, color=GRID_LINE, alpha=0.85, zorder=0)
    bar_cols = [GREEN if v > 0 else RED for v in pnl_arr]
    ax_pnl.bar(tx, pnl_arr, color=bar_cols, width=0.72, alpha=0.90, zorder=3)
    ax_pnl.axhline(0, color=TEXT_MAIN, linewidth=0.9, zorder=2)

    highlight_bars = {23, 32, 40, 43, 44, 47, 53, 56, 60, 61, 63, 64, 65}
    stagger_up = {44: 28, 53: 18, 61: 42, 63: 18, 64: 14}
    nudge_map = {60: (-0.35, "right"), 63: (-0.25, "right")}
    for k_i in range(n_trades):
        t_num = k_i + 1
        if t_num not in highlight_bars:
            continue
        pv = pnl_arr[k_i]
        va_align = "bottom" if pv > 0 else "top"
        y_pad = (22 + stagger_up.get(t_num, 0)) if pv > 0 else -24
        dx, h_align = nudge_map.get(t_num, (0.0, "center"))
        ax_pnl.text(
            t_num + dx, pv + y_pad,
            f"{syms_short[k_i]}\n{pv:+.0f}",
            fontsize=7.1, fontweight="bold",
            color=GREEN if pv > 0 else RED,
            ha=h_align, va=va_align,
        )

    ax_pnl.set_xlim(0, n_trades + 2.2)
    ax_pnl.set_ylim(-940, 1720)
    ax_pnl.set_xlabel(f"交易笔数序号 (#1 → #{n_trades}，#60 SNDK +561U、#63 INTC +1036U、#64 MSTR +1435U；#65 CRCL 逐仓止损 -706U 物理隔离保住九成胜利果实)", fontsize=8.9, color=TEXT_SUB)
    ax_pnl.set_ylabel("单笔净盈亏 (USDT)", fontsize=10.5, fontweight="bold", color=TEXT_MAIN)
    ax_pnl.set_title("② 逐笔净盈亏瀑布图（逐仓物理隔离验证：哪怕在6676U峰值撞上止损，也仅损失单槽局部本金）", fontsize=12.0, fontweight="bold", color=TEXT_MAIN, loc="left", pad=8)
    for sp_side in ("top", "right"):
        ax_pnl.spines[sp_side].set_visible(False)
    ax_pnl.spines["left"].set_color("#CBD5E1")
    ax_pnl.spines["bottom"].set_color("#CBD5E1")

    # --- SECTION 2 RIGHT: Dynamic Symbol Profit Contribution & Win/Loss Leaderboard ---
    ax_sym = fig.add_subplot(gs[2, 1])
    ax_sym.set_facecolor(BG_WHITE)
    ax_sym.grid(True, axis="x", linestyle="--", linewidth=0.7, color=GRID_LINE, alpha=0.85, zorder=0)

    sym_grp = df.groupby("symbol").agg(
        total_pnl=("netPnlUsd", "sum"),
        trades=("netPnlUsd", "count"),
        wins=("netPnlUsd", lambda s: int((s > 0).sum())),
    ).sort_values("total_pnl", ascending=True)

    new_pit_syms = {"AXTIUSDT", "BMNRUSDT", "IRENUSDT", "LITEUSDT", "QCOMUSDT", "TSMUSDT"}
    y_pos = np.arange(len(sym_grp))
    s_vals = sym_grp["total_pnl"].values
    s_cols = [GREEN if v >= 0 else RED for v in s_vals]
    s_names = [
        f"{'★' if idx in new_pit_syms else ''}{idx.replace('USDT','')} ({int(r['wins'])}胜{int(r['trades']-r['wins'])}负)"
        for idx, r in sym_grp.iterrows()
    ]
    ax_sym.barh(y_pos, s_vals, color=s_cols, height=0.68, alpha=0.90, zorder=3)
    ax_sym.axvline(0, color=TEXT_MAIN, linewidth=0.9, zorder=2)

    for yi, val in enumerate(s_vals):
        if val >= 0:
            ax_sym.text(val + 35, yi, f"+{val:.1f} U", va="center", ha="left", fontsize=8.0, fontweight="bold", color=GREEN)
        else:
            ax_sym.text(val - 35, yi, f"{val:.1f} U", va="center", ha="right", fontsize=8.0, fontweight="bold", color=RED)

    ax_sym.set_yticks(y_pos)
    ax_sym.set_yticklabels(s_names, fontsize=8.2, color=TEXT_MAIN, fontweight="bold")
    ax_sym.set_xlim(-1180, 3650)
    ax_sym.set_xlabel("累计贡献净盈亏 (USDT，INTC +1064U、CRWV +659U、SNDK +575U 多点开花降低单股依赖)", fontsize=8.9, color=TEXT_SUB)
    ax_sym.set_title(f"③ 开了哪些币？{len(sym_grp)} 个动态达标美股合约总净利贡献榜", fontsize=12.1, fontweight="bold", color=TEXT_MAIN, loc="left", pad=8)
    for sp_side in ("top", "right"):
        ax_sym.spines[sp_side].set_visible(False)
    ax_sym.spines["left"].set_color("#CBD5E1")
    ax_sym.spines["bottom"].set_color("#CBD5E1")

    # --- SECTION 3: Full 65-Trade Two-Column Ledger (#01-#33 & #34-#65) ---
    half = (n_trades + 1) // 2
    halves = [
        (df.iloc[:half].reset_index(drop=True), f"④ 全部 {n_trades} 笔复利流水总表（上半场 #01 – #{half:02d}：100.00 U → {df.iloc[half-1]['balanceAfterUsd']:,.2f} U 稳步筑底五倍半阶段）"),
        (df.iloc[half:].reset_index(drop=True), f"⑤ 全部 {n_trades} 笔复利流水总表（下半场 #{half+1:02d} – #{n_trades:02d}：{df.iloc[half-1]['balanceAfterUsd']:,.2f} U → {sp['finalEquity']:,.2f} U 三族融合冲刺阶段）"),
    ]
    milestone_nos = {1, 11, 17, 26, 32, 40, 44, 50, 51, 53, 56, 60, 61, 63, 64, 65}
    col_x = [0.012, 0.064, 0.232, 0.344, 0.424, 0.600, 0.703, 0.803, 0.908]
    headers = ["#", "开仓(北京时间)", "合约", "方向", "开仓→平仓价", "涨跌幅", "逐仓本金", "本单净利", "累计总净值"]

    for col_idx, (sub_df, tbl_title) in enumerate(halves):
        ax_tbl = fig.add_subplot(gs[3, col_idx])
        ax_tbl.set_axis_off()
        max_rows = max(half, n_trades - half)
        ax_tbl.set_xlim(0, 1)
        ax_tbl.set_ylim(max_rows + 1.4, -0.2)
        ax_tbl.set_title(tbl_title, fontsize=11.4, fontweight="bold", color=TEXT_MAIN, loc="left", pad=6)

        hdr_rect = FancyBboxPatch((0.0, 0.0), 1.0, 0.92, boxstyle="square,pad=0", facecolor="#1E293B", edgecolor="none")
        ax_tbl.add_patch(hdr_rect)
        for hx, htxt in zip(col_x, headers):
            ax_tbl.text(hx, 0.48, htxt, fontsize=8.3, fontweight="bold", color="#FFFFFF", va="center", ha="left")

        for r_i, r in sub_df.iterrows():
            y_top = r_i + 1.0
            t_no = int(r["tradeNo"])
            pnl_v = float(r["netPnlUsd"])
            is_win = pnl_v > 0

            if t_no in milestone_nos and is_win:
                row_bg = "#FEF9C3"
            elif t_no == 65:
                row_bg = "#FFF1F2"
            elif r_i % 2 == 1:
                row_bg = "#F8FAFC"
            else:
                row_bg = "#FFFFFF"

            r_rect = FancyBboxPatch((0.0, y_top), 1.0, 0.96, boxstyle="square,pad=0", facecolor=row_bg, edgecolor="#F1F5F9", linewidth=0.5)
            ax_tbl.add_patch(r_rect)

            bjt_short = str(r["entryTimeBeijing"])[5:16]
            sym_clean = ("★" if str(r["symbol"]) in new_pit_syms else "") + str(r["symbol"]).replace("USDT", "")
            side_cn = "做空" if r["side"] == "SHORT" else "做多"
            side_col = "#7C3AED" if r["side"] == "SHORT" else "#0284C7"
            ep, xp = float(r["entryPrice"]), float(r["exitPrice"])
            px_str = f"{ep:.2f}→{xp:.2f}" if ep < 1000 else f"{ep:.0f}→{xp:.0f}"
            mv_str = f"{float(r['grossRetPct']):+.2f}%"
            mg_str = f"{float(r['isolatedMargin']):.1f}U"
            pnl_str = f"{pnl_v:+.2f}U"
            bal_str = f"{float(r['balanceAfterUsd']):.2f}U"
            pnl_col = GREEN if is_win else RED

            yc = y_top + 0.48
            fw = "bold" if (t_no in milestone_nos or abs(pnl_v) >= 120) else "normal"
            ax_tbl.text(col_x[0], yc, f"{t_no:02d}", fontsize=7.9, fontweight=fw, color=TEXT_MUTED, va="center")
            ax_tbl.text(col_x[1], yc, bjt_short, fontsize=7.9, color=TEXT_SUB, va="center")
            ax_tbl.text(col_x[2], yc, sym_clean, fontsize=8.0, fontweight="bold", color=TEXT_MAIN, va="center")
            ax_tbl.text(col_x[3], yc, side_cn, fontsize=7.9, fontweight="bold", color=side_col, va="center")
            ax_tbl.text(col_x[4], yc, px_str, fontsize=7.8, color=TEXT_SUB, va="center")
            ax_tbl.text(col_x[5], yc, mv_str, fontsize=7.9, color=pnl_col, va="center")
            ax_tbl.text(col_x[6], yc, mg_str, fontsize=7.9, color=AMBER, va="center")
            ax_tbl.text(col_x[7], yc, pnl_str, fontsize=8.0, fontweight="bold", color=pnl_col, va="center")
            ax_tbl.text(col_x[8], yc, bal_str, fontsize=8.1, fontweight="bold", color=INDIGO if t_no in milestone_nos else TEXT_MAIN, va="center")

    poster_targets = [
        v8_out / "V8_100到5970零偷看三族融合复利全景图.png",
        v8_out / "equity_curve_v8.png",
        ws_out / "V8_100到5970零偷看三族融合复利全景图.png",
        art_dir / "V8_100到5970零偷看三族融合复利全景图.png",
    ]
    for pt in poster_targets:
        pt.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(pt, dpi=220, facecolor=BG_WHITE)
    plt.close(fig)
    print("Saved high-res white-background V8 compounding poster to:", [str(p) for p in poster_targets])


if __name__ == "__main__":
    render_v8_visualizations()
