"""一次性检验“止盈 ≥ 3%”选中方案，对照原方案：60 个从未用过的币（成交额排名第 121–180 名），2025-01 → 2026-10。
熔断只在这 60 个币之间执行。已有报告时拒绝重跑（--rerun 仅复现）。输出 tp3/HOLDOUT_REPORT.md、tp3/holdout_report.json"""
from __future__ import annotations

import argparse
import json

import pandas as pd

import tp3_dev as T
from pf_sim import breaker, simulate

ROOT = T.ROOT
START, END = "2025-01-01", "2026-10-31 23:59"
GATES = ["交易数 ≥ 100", "止盈成交的单每笔净收益都 > 3%", "盈利单中 ≥ 75% 净收益 > 3%", "每笔平均 R ≥ 0.05", "总盈利 ÷ 总亏损 ≥ 1.2",
         "全部单平均每笔净收益 ≥ 原方案", "成交需穿过 0.1% 时每笔平均净收益 > 0", "每笔风险 0.5% 复利：年化 > 0 且最大回撤 ≤ 20%"]


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--rerun", action="store_true"); a = ap.parse_args()
    out = ROOT / "tp3" / "holdout_report.json"
    if out.exists() and not a.rerun:
        raise SystemExit("已运行过；复现加 --rerun。")
    fr = json.loads((ROOT / "tp3" / "frozen.json").read_text())
    if {c: T.sha(ROOT / c) for c in fr["code_sha256"]} != fr["code_sha256"]:
        raise SystemExit("代码与冻结摘要不一致")
    if {s: T.sha(ROOT / "holdout4" / "data" / f"{s}_1m.parquet") for s in fr["holdout4_symbols"]} != fr["holdout4_sha256"]:
        raise SystemExit("检验数据与冻结摘要不一致")
    v = tuple(fr["variant"]); parts = {"sel": [], "base": [], "strict": []}
    for s in fr["holdout4_symbols"]:
        df, fund = T.load(s, "holdout4")
        parts["sel"].append(T.run_variant(df, fund, v, START, END))
        parts["base"].append(T.run_variant(df, fund, T.VARIANTS["base"], START, END))
        parts["strict"].append(T.run_variant(df, fund, v, START, END, through=0.001))
        print(s, flush=True)
    t = {k: breaker(pd.concat([x for x in p if len(x)], ignore_index=True), 3, 240) for k, p in parts.items()}
    ss, sb, sx = T.stats(t["sel"]), T.stats(t["base"]), T.stats(t["strict"])
    by = t["sel"].groupby("symbol").net.sum()
    pf = {f"{r:.2%}": simulate(t["sel"], {"WICK": r}, START, END) for r in (0.0025, 0.005, 0.01)}
    pfb = simulate(t["base"], {"WICK": 0.005}, START, END)
    g = [ss["trades"] >= 100, (ss["min_tp_net_pct"] or 0) > 3, (ss["share_of_wins_above_3pct"] or 0) >= 0.75, ss["avg_R"] >= 0.05,
         (ss["profit_factor"] or 0) >= 1.2, ss["avg_net_pct"] >= sb["avg_net_pct"], sx.get("avg_net_pct", -1) > 0,
         pf["0.50%"].get("cagr_pct", -1) > 0 and pf["0.50%"].get("max_dd_pct", 999) <= 20]
    rep = {"selected": fr["selected"], "variant": fr["variant"], "symbols": fr["holdout4_symbols"], "selected_stats": ss, "baseline_stats": sb,
           "strict_fill_stats": sx, "coins_positive": f"{int((by > 0).sum())}/{by.size}", "portfolio_selected": pf, "portfolio_baseline_0.5pct": pfb,
           "by_quarter_sum_net_pct": {str(k): round(float(x * 100), 1) for k, x in t["sel"].groupby(t["sel"].exit_time.dt.to_period("Q")).net.sum().items()},
           "gates": dict(zip(GATES, map(bool, g))), "passed": bool(all(g))}
    out.write_text(json.dumps(rep, indent=2, ensure_ascii=False, default=str))
    t["sel"].to_parquet(ROOT / "tp3" / "holdout_trades.parquet", index=False)
    fl, r, s_, H = v
    L = ["# 一次性检验：每笔止盈 ≥ 3% 的插针方案", "",
         f"- 方案 {fr['selected']}：挂单深度 = max(24σ, {fl:.1%})，止盈 {r}×针深（≥ {fl * r:.1%}），止损 {s_}×针深，最长 {H} 分钟；只做多；熔断 3 个币 / 240 分钟",
         f"- 60 个从未用过的币（成交额排名第 121–180 名），{START} → 2026-10-31", "", "## 预登记门槛", "", "| 门槛 | 结果 |", "|---|---|"]
    L += [f"| {k} | {'通过' if x else '未通过'} |" for k, x in rep["gates"].items()]
    L += ["", f"**结论：{'全部通过' if rep['passed'] else '未通过'}**", "",
          "| | 交易数 | 胜率 | 盈利单平均 % | 亏损单平均 % | 全部单平均 % | 止盈单最小净收益 % | 盈利单 >3% 占比 | 每笔 R | 总 R | 回撤 R | 最差单笔 % |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for n, x in (("新方案", ss), ("原方案", sb), ("新方案 + 成交需穿过 0.1%", sx)):
        L.append(f"| {n} | {x['trades']} | {x.get('win_rate')} | {x.get('avg_win_pct')} | {x.get('avg_loss_pct')} | {x.get('avg_net_pct')} | {x.get('min_tp_net_pct')} | "
                 f"{x.get('share_of_wins_above_3pct')} | {x.get('avg_R')} | {x.get('sum_R')} | {x.get('maxdd_R')} | {x.get('worst_trade_pct')} |")
    L += ["", f"盈利币种：{rep['coins_positive']}；平仓方式：{ss.get('exit_reasons')}", "",
          "| 组合（复利） | 年化 % | 总收益 % | 最大回撤 % | 最差月 % |", "|---|---|---|---|---|"]
    for k, p_ in pf.items():
        L.append(f"| 新方案，每笔风险 {k} | {p_.get('cagr_pct')} | {p_.get('total_return_pct')} | {p_.get('max_dd_pct')} | {p_.get('worst_month_pct')} |")
    L += [f"| 原方案，每笔风险 0.50% | {pfb.get('cagr_pct')} | {pfb.get('total_return_pct')} | {pfb.get('max_dd_pct')} | {pfb.get('worst_month_pct')} |", "",
          f"分季度逐笔合计 %：{rep['by_quarter_sum_net_pct']}", ""]
    (ROOT / "tp3" / "HOLDOUT_REPORT.md").write_text("\n".join(L))
    print("\n".join(L))


if __name__ == "__main__":
    main()
