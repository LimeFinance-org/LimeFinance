"""一次性检验“熔断 + 大盘区间过滤”，对照原方案（只有熔断）。两组从未运行过插针策略的数据：
- 时间留出：原 12 个币 2020-01 → 2021-12（不同的行情事件）；
- 币种留出：成交额排名第 61–120 名的 60 个新币，2025-01 → 2026-10。
两组都通过才算通过。python mk_holdout.py --freeze 冻结；已有报告时拒绝重跑（--rerun 仅复现）。
"""
from __future__ import annotations

import argparse
import hashlib
import json

import numpy as np
import pandas as pd

import mk_data as M
import opt_dev as O
from pf_sim import breaker, simulate

ROOT = M.P.ROOT
CODE = ["pf_sim.py", "opt_dev.py", "mk_data.py", "mk_holdout.py"]
GATES = ["交易数 ≥ 100", "每笔平均 R ≥ 0.05", "总盈利 ÷ 总亏损 ≥ 1.2", "总 R（利润）不低于原方案",
         "成交需穿过 0.1% 时每笔平均净收益 > 0", "每笔风险 0.5% 复利：年化 > 0 且最大回撤 ≤ 20%"]
TESTS = {"time_2020_2021": ("time2021", "2020-01-01", "2021-12-31 23:59"), "coins_rank61_120": ("holdout3", "2025-01-01", "2026-10-31 23:59")}


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def stats(t):
    if not len(t):
        return {"trades": 0, "sum_R": 0.0, "avg_R": 0.0}
    t = t.sort_values("exit_time"); R = t.R.to_numpy(); eq = np.concatenate([[0], np.cumsum(R)])
    pos, neg = t.net[t.net > 0].sum(), -t.net[t.net < 0].sum(); by = t.groupby("symbol").R.sum()
    return {"trades": int(len(t)), "avg_R": round(float(R.mean()), 4), "sum_R": round(float(R.sum()), 1),
            "maxdd_R": round(float(np.max(np.maximum.accumulate(eq) - eq)), 1), "avg_net_pct": round(float(t.net.mean() * 100), 3),
            "win_rate": round(float((t.net > 0).mean()), 3), "profit_factor": round(float(pos / neg), 3) if neg > 0 else None,
            "coins_positive": f"{int((by > 0).sum())}/{by.size}", "worst_trade_pct": round(float(t.net.min() * 100), 1),
            "by_quarter_sum_R": {str(k): round(float(v), 1) for k, v in t.groupby(t.exit_time.dt.to_period("Q")).R.sum().items()}}


def fills(uni, syms, start, end, panel, through=None):
    parts = []
    for s in syms:
        df, fund = M.load_holdout(s, uni)
        tr = O.run_cfg(df, fund, *M.BASE, start, end, through=through)
        if len(tr):
            parts.append(M.attach(tr, panel).assign(universe=uni))
    return pd.concat(parts, ignore_index=True)


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--freeze", action="store_true"); ap.add_argument("--rerun", action="store_true")
    a = ap.parse_args()
    fz = ROOT / "mk" / "frozen.json"
    h3 = json.loads((ROOT / "holdout3" / "selected.json").read_text())
    if a.freeze:
        fz.write_text(json.dumps({"rule": {"band_lo": M.BAND_LO, "band_hi": M.BAND_HI, "breaker": [M.BRK_K, M.BRK_W], "base": list(M.BASE)},
                                  "tests": TESTS, "gates": GATES, "holdout3_symbols": h3["selected"], "holdout3_sha256": h3["sha256"],
                                  "time_sha256": {s: sha(M.HOLD_TIME_DIR / f"{s}_1m.parquet") for s in M.P.ORIG},
                                  "code_sha256": {c: sha(ROOT / c) for c in CODE}}, indent=2, ensure_ascii=False)); print("frozen"); return
    out = ROOT / "mk" / "holdout_report.json"
    if out.exists() and not a.rerun:
        raise SystemExit("已运行过；复现加 --rerun。")
    fr = json.loads(fz.read_text())
    if {c: sha(ROOT / c) for c in CODE} != fr["code_sha256"]:
        raise SystemExit("代码与冻结摘要不一致")
    rep = {"rule": fr["rule"], "tests": {}}
    for name, (uni, start, end) in TESTS.items():
        syms = M.P.ORIG if uni == "time2021" else fr["holdout3_symbols"]
        panel = M.market_panel_2021() if uni == "time2021" else M.market_panel()[["open_time", "mkt_z15"]]
        raw = fills(uni, syms, start, end, panel); raw["strategy"] = "WICK"
        strict = fills(uni, syms, start, end, panel, through=0.001); strict["strategy"] = "WICK"
        base, rule, rule_strict = breaker(raw, M.BRK_K, M.BRK_W), M.apply_rule(raw), M.apply_rule(strict)
        sb, sr, sx = stats(base), stats(rule), stats(rule_strict)
        pf_r = simulate(rule, {"WICK": 0.005}, start, end); pf_b = simulate(base, {"WICK": 0.005}, start, end)
        bins = pd.cut(raw.mkt_z15, [-np.inf, -6, -3, -0.5, np.inf], labels=["<=-6", "-6~-3", "-3~-0.5", ">-0.5"])
        g = [sr["trades"] >= 100, sr["avg_R"] >= 0.05, (sr.get("profit_factor") or 0) >= 1.2, sr["sum_R"] >= sb["sum_R"],
             sx.get("avg_net_pct", -1) > 0, pf_r.get("cagr_pct", -1) > 0 and pf_r.get("max_dd_pct", 999) <= 20]
        rep["tests"][name] = {"symbols": syms, "period": [start, end], "all_fills": stats(raw), "baseline": sb, "rule": sr, "rule_strict_fill": sx,
                              "portfolio_rule_0.5pct": pf_r, "portfolio_baseline_0.5pct": pf_b,
                              "portfolio_rule_1pct": simulate(rule, {"WICK": 0.01}, start, end),
                              "avg_R_by_market_state": raw.groupby(bins, observed=False).R.agg(["size", "mean"]).round(3).to_dict("index"),
                              "gates": dict(zip(GATES, map(bool, g))), "passed": bool(all(g))}
        rule.to_parquet(ROOT / "mk" / f"trades_{name}.parquet", index=False)
        print(name, "done", flush=True)
    rep["passed"] = all(v["passed"] for v in rep["tests"].values())
    out.write_text(json.dumps(rep, indent=2, ensure_ascii=False, default=str))
    L = ["# 一次性检验：熔断 + 大盘区间过滤（对照：只有熔断）", "",
         f"规则：插针基准参数不变；熔断 {M.BRK_W} 分钟内 ≥{M.BRK_K} 个币被扎穿则停；只在 {M.BAND_LO} < 12 个主流币 15 分钟平均 z ≤ {M.BAND_HI} 时挂单。", ""]
    titles = {"time_2020_2021": "时间留出：原 12 个币，2020-01 → 2021-12", "coins_rank61_120": "币种留出：排名 61–120 的 60 个新币，2025-01 → 2026-10"}
    for name, r in rep["tests"].items():
        L += [f"## {titles[name]}", "", "| 门槛 | 结果 |", "|---|---|"] + [f"| {k} | {'通过' if v else '未通过'} |" for k, v in r["gates"].items()]
        L += ["", f"**{'通过' if r['passed'] else '未通过'}**", "",
              "| | 交易数 | 每笔 R | 总 R | 回撤 R | 每笔净 % | 胜率 | 盈亏总比 | 盈利币种 | 最差单笔 % |", "|---|---|---|---|---|---|---|---|---|---|"]
        for n, s in (("新规则", r["rule"]), ("原方案", r["baseline"]), ("新规则 + 成交需穿过 0.1%", r["rule_strict_fill"]), ("不加任何过滤", r["all_fills"])):
            L.append(f"| {n} | {s['trades']} | {s['avg_R']} | {s['sum_R']} | {s.get('maxdd_R')} | {s.get('avg_net_pct')} | {s.get('win_rate')} | "
                     f"{s.get('profit_factor')} | {s.get('coins_positive')} | {s.get('worst_trade_pct')} |")
        L += ["", "| 组合（复利） | 年化 % | 总收益 % | 最大回撤 % | 最差月 % |", "|---|---|---|---|---|"]
        for n, p_ in (("新规则，每笔风险 0.5%", r["portfolio_rule_0.5pct"]), ("原方案，每笔风险 0.5%", r["portfolio_baseline_0.5pct"]),
                      ("新规则，每笔风险 1%", r["portfolio_rule_1pct"])):
            L.append(f"| {n} | {p_.get('cagr_pct')} | {p_.get('total_return_pct')} | {p_.get('max_dd_pct')} | {p_.get('worst_month_pct')} |")
        L += ["", f"按大盘状态的每笔 R（全部成交，未过滤）：{r['avg_R_by_market_state']}", "", f"新规则分季度总 R：{r['rule']['by_quarter_sum_R']}", ""]
    L += [f"**总结论：{'两组都通过' if rep['passed'] else '未通过'}**", ""]
    (ROOT / "mk" / "HOLDOUT_REPORT.md").write_text("\n".join(L))
    print("\n".join(L))


if __name__ == "__main__":
    main()
