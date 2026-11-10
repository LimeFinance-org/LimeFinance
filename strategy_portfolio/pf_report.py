"""仓位比重与策略比重分析（历史回测）。输出 artifacts/portfolio.json 与 artifacts/PORTFOLIO_REPORT.md"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd

from pf_sim import breaker, scale_for_dd, simulate

K, W = 3, 240                      # 熔断：在 2022–2024 原 12 币上选出
START, END = "2022-03-13", "2026-10-31 23:59"


def main():
    t = pd.read_parquet("data/trades.parquet")
    t = breaker(t, K, W)
    orig = t[t.universe == "orig12"]
    allc = t[t.entry_time >= "2025-01-01"]                         # 26 个币，2025–2026
    out = {}
    # 1) 月度相关性（按 R 汇总）
    m = orig.assign(R=orig.net / orig.stop_pct, mo=orig.exit_time.dt.to_period("M")).pivot_table(
        index="mo", columns="strategy", values="R", aggfunc="sum").fillna(0)
    m = m[m.index >= pd.Period(START[:7], "M")]
    out["monthly_corr_R"] = round(float(m.EMA.corr(m.WICK)), 3)
    # 2) 单策略，不同每笔风险
    out["single"] = {f"{s}@{f:.2%}": simulate(orig, {s: f}, START, END) for s in ("EMA", "WICK") for f in (0.005, 0.01, 0.02)}
    # 3) 策略比重 × 回撤预算（全段，事后假设）
    ratios = {"只做均线带": {"EMA": 1, "WICK": 0}, "只做插针": {"EMA": 0, "WICK": 1}, "1:1": {"EMA": 1, "WICK": 1},
              "1:2": {"EMA": 1, "WICK": 2}, "1:3": {"EMA": 1, "WICK": 3}, "2:1": {"EMA": 2, "WICK": 1}}
    out["by_ratio_and_dd"] = {}
    for name, r in ratios.items():
        for dd in (0.15, 0.25, 0.35):
            f, res = scale_for_dd(orig, r, dd, START, END)
            out["by_ratio_and_dd"][f"{name}|{int(dd * 100)}%"] = {"risk_unit": round(f, 5),
                                                                  "risk_per_trade": {k: round(v * f, 5) for k, v in r.items()}, **res}
    # 4) 因果检验：只用 2022–2024 定仓位（回撤 25% 预算），原样用于 2025–2026
    out["causal_check"] = {}
    for name, r in ratios.items():
        f, dev = scale_for_dd(orig, r, 0.25, START, "2024-12-31 23:59")
        rk = {k: v * f for k, v in r.items()}
        out["causal_check"][name] = {"risk_per_trade": {k: round(v, 5) for k, v in rk.items()}, "dev_2022_2024": dev,
                                     "test_2025_2026_orig12": simulate(orig, rk, "2025-01-01", END),
                                     "test_2025_2026_26coins": simulate(allc, rk, "2025-01-01", END)}
    json.dump(out, open("artifacts/portfolio.json", "w"), indent=1, ensure_ascii=False, default=str)
    L = ["# 仓位比重与策略比重（历史回测）", "",
         f"- 策略：均线带固定配置（4h 排列成形，3:1）；插针（只做多 24σ）+ 全市场熔断（{W} 分钟内已有 ≥{K} 笔插针成交则不做）",
         f"- 原 12 个币，{START[:10]} → 2026-10；按每笔风险比例下单、复利；权益按平仓时刻计（不含持仓浮亏）",
         f"- 两策略月度 R 相关系数：{out['monthly_corr_R']}", "", "## 单策略：每笔风险", "",
         "| 策略 @ 每笔风险 | 年化 % | 总收益 % | 最大回撤 % | Calmar | 最差月 % | 最大杠杆 |", "|---|---|---|---|---|---|---|"]
    for k, v in out["single"].items():
        L.append(f"| {k} | {v['cagr_pct']} | {v['total_return_pct']} | {v['max_dd_pct']} | {v['calmar']} | {v['worst_month_pct']} | {v['max_leverage']} |")
    L += ["", "## 策略比重 × 回撤预算（全段事后假设：仓位按全段回撤反推）", "",
          "| 比重（均线带:插针） | 回撤预算 | 每笔风险（均线带 / 插针） | 年化 % | 总收益 % | 实际回撤 % | Sharpe | 最大杠杆 |", "|---|---|---|---|---|---|---|---|"]
    for k, v in out["by_ratio_and_dd"].items():
        n, dd = k.split("|"); rp = v["risk_per_trade"]
        L.append(f"| {n} | {dd} | {rp.get('EMA', 0):.2%} / {rp.get('WICK', 0):.2%} | {v['cagr_pct']} | {v['total_return_pct']} | "
                 f"{v['max_dd_pct']} | {v['sharpe_monthly']} | {v['max_leverage']} |")
    L += ["", "## 因果检验：只用 2022–2024 定仓位（25% 回撤预算），原样用于 2025–2026", "",
          "| 比重 | 每笔风险（均线带 / 插针） | 2022–24 年化 % / 回撤 % | 2025–26 原 12 币 年化 % / 回撤 % | 2025–26 26 币 年化 % / 回撤 % |", "|---|---|---|---|---|"]
    for k, v in out["causal_check"].items():
        rp = v["risk_per_trade"]; a, b, c = v["dev_2022_2024"], v["test_2025_2026_orig12"], v["test_2025_2026_26coins"]
        L.append(f"| {k} | {rp.get('EMA', 0):.2%} / {rp.get('WICK', 0):.2%} | {a.get('cagr_pct')} / {a.get('max_dd_pct')} | "
                 f"{b.get('cagr_pct')} / {b.get('max_dd_pct')} | {c.get('cagr_pct')} / {c.get('max_dd_pct')} |")
    open("artifacts/PORTFOLIO_REPORT.md", "w").write("\n".join(L) + "\n")
    print("\n".join(L))


if __name__ == "__main__":
    main()
