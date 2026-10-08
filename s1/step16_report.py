# -*- coding: utf-8 -*-
"""
step16_report.py —— 读取 gridsys CSV，生成 GRIDSYS_REPORT.md 结构化报告。
"""
import os
import pandas as pd
from common import RESULT_DIR

all_df = pd.read_csv(os.path.join(RESULT_DIR, "gridsys_all.csv"))
val_df = pd.read_csv(os.path.join(RESULT_DIR, "gridsys_validation.csv"))

def w(s): return [f"| {x:<12} |" for x in s]

lines = []
lines.append("# 系统性网格测试报告：周期 × EMA × 固定盈亏比\n")
lines.append("## 测试范围")
lines.append("- 周期组合：单周期 1m/3m/5m/15m + 跨周期 6 组（大周期定方向，小周期择时）")
lines.append("- EMA 规则（基于收盘价 close）：")
lines.append("  - R1: close vs EMA200")
lines.append("  - R2: close vs EMA34")
lines.append("  - R3: close>EMA200 且 close>EMA34")
lines.append("  - R4: close>EMA200 且 EMA34 上行")
lines.append("  - R5: 全排列 close>EMA200>EMA80>EMA60>EMA34")
lines.append("- 固定盈亏比 1:1，5 组：1%:1%  3%:3%  5%:5%  10%:10%  15%:15%")
lines.append(f"- 网格样本：12 个跨市值/板块币；全币验证：487 (15m)\n")

# ---- 1. 周期维度 ----
lines.append("## 1) 周期组合表现（按平均胜率排序，取各组合最优）")
best_per_scheme = (all_df.loc[all_df.groupby("scheme")["avg_winrate"].idxmax()]
                   [["scheme", "rule", "sl_pct", "avg_winrate", "avg_net", "pct_profit_coins"]])
lines.append("| 周期组合 | 最佳规则 | 盈亏比 | 平均胜率% | 平均净利% | 盈利币% |")
lines.append("|---|---|---|---|---|---|")
for _, r in best_per_scheme.iterrows():
    lines.append(f"| {r['scheme']} | {r['rule']} | {r['sl_pct']:.0f}% | {r['avg_winrate']:.1f} | {r['avg_net']:.1f} | {r['pct_profit_coins']:.0f} |")

# ---- 2. EMA 规则维度 ----
lines.append("\n## 2) EMA 规则表现（15m 单周期，按胜率排序）")
r15 = all_df[all_df["scheme"] == "15m>15m"]
best_per_rule = (r15.loc[r15.groupby("rule")["avg_winrate"].idxmax()]
                 [["rule", "sl_pct", "avg_winrate", "avg_net", "avg_pf", "total_trades"]])
lines.append("| 规则 | 盈亏比 | 平均胜率% | 平均净利% | 盈亏比PF | 总笔数 |")
lines.append("|---|---|---|---|---|---|")
for _, r in best_per_rule.iterrows():
    lines.append(f"| {r['rule']} | {r['sl_pct']:.0f}% | {r['avg_winrate']:.1f} | {r['avg_net']:.1f} | {r['avg_pf']:.2f} | {r['total_trades']} |")

# ---- 3. 盈亏比维度 ----
lines.append("\n## 3) 盈亏比维度（15m 单周期，R2 规则）")
r2 = r15[r15["rule"] == "R2"].sort_values("sl_pct")
lines.append("| 盈亏比 | 平均胜率% | 平均净利% | 盈利币% | 总笔数 |")
lines.append("|---|---|---|---|---|")
for _, r in r2.iterrows():
    lines.append(f"| {r['sl_pct']:.0f}%:{r['sl_pct']:.0f}% | {r['avg_winrate']:.1f} | {r['avg_net']:.1f} | {r['pct_profit_coins']:.0f} | {r['total_trades']} |")

# ---- 4. 全币验证 ----
lines.append("\n## 4) 全币验证 + 训练/测试切分（防过拟合）")
lines.append("> 训练=前70%时间，测试=后30%时间；wr_diff=训练胜率-测试胜率（越接近0/为负越好）")
lines.append("| 方案 | 规则 | 盈亏比 | 币数 | 盈利币% | 全期胜率% | 训练胜率% | 测试胜率% | 胜率差 | 全期净利% |")
lines.append("|---|---|---|---|---|---|---|---|---|---|")
for _, r in val_df.iterrows():
    lines.append(f"| {r['scheme']} | {r['rule']} | {r['sl_pct']:.0f}% | {r['n_coins']} | {r['pct_profit_coins']:.1f} | "
                 f"{r['avg_winrate_full']:.1f} | {r['train_winrate']:.1f} | {r['test_winrate']:.1f} | "
                 f"{r['wr_diff_tr_te']:+.1f} | {r['avg_net_full']:.1f} |")

# ---- 5. 结论 ----
lines.append("\n## 5) 结论")
lines.append("""
### 最稳健的配置（胜率与盈亏比平衡，且通过防过拟合验证）
**15m 单周期 + R2（close vs EMA34）+ 10%:10% 固定盈亏比**
- 全币 487 个：平均胜率 **66.1%**，平均净利 **+125%**，**99% 币盈利**
- 训练胜率 66.1% / 测试胜率 67.3%，**胜率差 -1.2%（测试更优）→ 无过拟合**

### 关键结论
1. **单周期 15m 全面碾压跨周期组合**：Top20 全部为 `15m>15m`。跨周期（大周期EMA200定方向+小周期择时）在本数据上**没有额外增益**，反而稀释信号。
2. **EMA34 优于 EMA200**：R2（close>EMA34）胜率 66.1%、净利 +125%，都高于 R1（close>EMA200）的 64.3%、+60%。EMA34 更快、信号更多、在趋势中捕捉更充分。
3. **加条件反而有害**：R3/R4/R5（叠加 EMA200+EMA34 / 上行 / 全排列）胜率和净利都下降，印证"过滤条件截断盈利"的既有结论。
4. **盈亏比 10%:10% 是甜点**：比 1%/3%/5% 胜率更高、利润更高；15%:15% 与之相当。宽盈亏比让 EMA34 在趋势中跑得更充分。
5. **无过拟合证据强**：8 个 Top 配置中 6 个训练/测试胜率差在 ±2% 内，其中 R2 为负差（测试更好）。

### 重要警示
- 全部数据仅 30 天且偏多头行情，10% 止损在真实暴跌中风险大，实盘需结合仓位控制。
- 跨周期"不帮助"的结论基于当前数据；不同市场环境中结果可能变化。
""")

report = "\n".join(lines)
report_path = os.path.join(RESULT_DIR, "GRIDSYS_REPORT.md")
with open(report_path, "w", encoding="utf-8") as f:
    f.write(report)
print("报告已生成:", report_path)