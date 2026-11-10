"""一次性检验：opt_dev 选出的配置 vs 原配置（基准），在 36 个从未用过的币上（2025-01 → 2026-10）。
熔断只在这 36 个币之间执行。已有报告时拒绝重跑（--rerun 仅复现）。输出 holdout2/REPORT.md、holdout2/report.json"""
from __future__ import annotations

import argparse
import json

import pandas as pd

import opt_dev as O
import pf_trades as P
from pf_sim import simulate

H2 = P.ROOT / "holdout2"
START, END = "2025-01-01", "2026-10-31 23:59"
GATES = ["交易数 ≥ 150", "每笔平均 R ≥ 0.05", "总盈利 ÷ 总亏损 ≥ 1.2", "盈利币种占比 ≥ 55%",
         "成交需穿过 0.1% 时每笔平均净收益 > 0", "组合复利（每笔 ≤1 倍、总 ≤3 倍）年化 > 0 且最大回撤 ≤ 35%",
         "优化配置的总 R ≥ 原配置的总 R"]


def stats(t):
    if not len(t):
        return {"trades": 0, "sum_R": 0.0}
    pos, neg = t.net[t.net > 0].sum(), -t.net[t.net < 0].sum(); by = t.groupby("symbol").net.sum()
    return {"trades": int(len(t)), "avg_R": round(float(t.R.mean()), 4), "sum_R": round(float(t.R.sum()), 1),
            "avg_net_pct": round(float(t.net.mean() * 100), 3), "win_rate": round(float((t.net > 0).mean()), 3),
            "profit_factor": round(float(pos / neg), 3) if neg > 0 else None, "coins_traded": int(by.size),
            "coins_positive": int((by > 0).sum()), "coin_share_positive": round(float((by > 0).mean()), 3),
            "by_quarter_sum_R": {str(k): round(float(v), 1) for k, v in t.groupby(t.exit_time.dt.to_period("Q")).R.sum().items()}}


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--rerun", action="store_true"); a = ap.parse_args()
    out = H2 / "report.json"
    if out.exists() and not a.rerun:
        raise SystemExit("已运行过；复现加 --rerun。")
    fr = json.loads((P.ROOT / "opt" / "frozen.json").read_text())
    if {c: O.sha(P.ROOT / c) for c in fr["code_sha256"]} != fr["code_sha256"]:
        raise SystemExit("代码与冻结摘要不一致")
    if {s: O.sha(H2 / "data" / f"{s}_1m.parquet") for s in fr["holdout_symbols"]} != fr["holdout_sha256"]:
        raise SystemExit("检验数据与冻结摘要不一致")
    S, B = fr["selected"], fr["baseline"]
    raw = {"sel": [], "base": [], "sel_strict": []}
    for sym in fr["holdout_symbols"]:
        df, fund = O.load(sym, "holdout2")
        raw["sel"].append(O.run_cfg(df, fund, S["k"], S["r"], S["s"], S["H"], S["trend"], START, END))
        raw["base"].append(O.run_cfg(df, fund, B["k"], B["r"], B["s"], B["H"], B["trend"], START, END))
        raw["sel_strict"].append(O.run_cfg(df, fund, S["k"], S["r"], S["s"], S["H"], S["trend"], START, END, through=0.001))
        print(sym, flush=True)
    t = {k: pd.concat([x for x in v if len(x)], ignore_index=True) for k, v in raw.items()}
    sel = O.post(t["sel"], S["K"], S["W"], S["liq"]); base = O.post(t["base"], B["K"], B["W"], B["liq"])
    strict = O.post(t["sel_strict"], S["K"], S["W"], S["liq"])
    ss, sb, sx = stats(sel), stats(base), stats(strict)
    pf_s = simulate(sel, {"WICK": 0.05}, START, END); pf_b = simulate(base, {"WICK": 0.05}, START, END)
    g = [ss["trades"] >= 150, ss["avg_R"] >= 0.05, (ss["profit_factor"] or 0) >= 1.2, ss["coin_share_positive"] >= 0.55,
         sx.get("avg_net_pct", -1) > 0, pf_s.get("cagr_pct", -1) > 0 and pf_s.get("max_dd_pct", 999) <= 35, ss["sum_R"] >= sb["sum_R"]]
    rep = {"selected": S, "baseline": B, "symbols": fr["holdout_symbols"], "selected_stats": ss, "baseline_stats": sb,
           "selected_strict_fill": sx, "portfolio_selected_1x": pf_s, "portfolio_baseline_1x": pf_b,
           "portfolio_selected_risk1pct": simulate(sel, {"WICK": 0.01}, START, END),
           "gates": dict(zip(GATES, map(bool, g))), "passed": bool(all(g))}
    out.write_text(json.dumps(rep, indent=2, ensure_ascii=False, default=str))
    sel.to_parquet(H2 / "trades_selected.parquet", index=False)
    L = ["# 第二批 36 个新币一次性检验：优化配置 vs 原配置", "",
         f"- 币：{', '.join(fr['holdout_symbols'])}", f"- 期间 {START} → 2026-10-31；熔断只在这 36 个币之间执行",
         f"- 优化配置：{S}", f"- 原配置：{B}", "", "## 预登记门槛", "", "| 门槛 | 结果 |", "|---|---|"]
    L += [f"| {k} | {'通过' if v else '未通过'} |" for k, v in rep["gates"].items()]
    L += ["", f"**结论：{'全部通过' if rep['passed'] else '未通过'}**", "", "| | 交易数 | 每笔 R | 总 R | 每笔净 % | 胜率 | 盈亏总比 | 盈利币种 |",
          "|---|---|---|---|---|---|---|---|"]
    for n, s in (("优化配置", ss), ("原配置", sb), ("优化配置 + 成交需穿过 0.1%", sx)):
        L.append(f"| {n} | {s['trades']} | {s.get('avg_R')} | {s.get('sum_R')} | {s.get('avg_net_pct')} | {s.get('win_rate')} | "
                 f"{s.get('profit_factor')} | {s.get('coins_positive')}/{s.get('coins_traded')} |")
    L += ["", "| 组合（复利） | 年化 % | 总收益 % | 最大回撤 % | 最差月 % |", "|---|---|---|---|---|"]
    for n, r in (("优化配置，每笔 1 倍资金", pf_s), ("原配置，每笔 1 倍资金", pf_b), ("优化配置，每笔风险 1%", rep["portfolio_selected_risk1pct"])):
        L.append(f"| {n} | {r.get('cagr_pct')} | {r.get('total_return_pct')} | {r.get('max_dd_pct')} | {r.get('worst_month_pct')} |")
    L += ["", f"分季度总 R（优化 / 原）：{ss['by_quarter_sum_R']} / {sb['by_quarter_sum_R']}", ""]
    (H2 / "REPORT.md").write_text("\n".join(L))
    print("\n".join(L))


if __name__ == "__main__":
    main()
