"""第 3 步一次性检验：插针（只做多 24σ）+ 全市场熔断（4 小时内 ≥3 笔则不接），参数全部沿用，不做任何调整。
- 币：newbatch/selected.json 的 24 个从未用过的币（按 2024Q4 成交额排名选出）；
- 期间：2025-01-01 → 2026-10-31；
- 主方案：只在这 24 个币之间执行熔断；与之前 26 个币合并执行熔断的版本仅报告；
- 门槛见 GATES；已有报告时拒绝重跑（--rerun 仅复现）。
输出 newbatch/report.json、newbatch/REPORT.md
"""
from __future__ import annotations

import argparse
import hashlib
import json

import numpy as np
import pandas as pd

import pf_trades as P
from pf_sim import breaker, simulate

ROOT = P.ROOT
NB = ROOT / "newbatch"
START, END = "2025-01-01", "2026-10-31 23:59"
K, W = 3, 240
GATES = ["交易数 ≥ 150", "每笔平均 R ≥ 0.05", "总盈利 ÷ 总亏损 ≥ 1.2", "盈利币种占比 ≥ 55%",
         "成交需穿过 0.1% 时每笔平均净收益 > 0", "组合复利（每笔 ≤1 倍、总 ≤3 倍）年化 > 0 且最大回撤 ≤ 35%"]
CODE = ["pf_trades.py", "pf_sim.py", "nb_run.py"]


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def bars(sym):
    df = pd.read_parquet(NB / "data" / f"{sym}_1m.parquet", columns=["open_time", "open", "high", "low", "close"])
    df["time"] = pd.to_datetime(df.open_time, unit="ms"); df["symbol"] = sym
    df["contig"] = df.open_time.diff().fillna(60_000).eq(60_000)
    df["sigma_pct"] = P.sigma_pct(df).astype(np.float32)
    df["valid_feat"] = np.arange(len(df)) >= 10080
    return df


def funding(sym):
    p = NB / "data" / f"{sym}_funding.csv"
    if not p.exists():
        return None
    f = pd.read_csv(p).dropna(); f["time"] = f["time"].astype("int64")
    return f.sort_values("time").reset_index(drop=True)


def stats(w):
    if not len(w):
        return {"trades": 0}
    R = w.net / w.stop_pct; pos, neg = w.net[w.net > 0].sum(), -w.net[w.net < 0].sum()
    by = w.groupby("symbol").net.sum()
    day = w.assign(d=w.entry_time.dt.date).groupby("d").net.agg(["size", "sum"])
    return {"trades": int(len(w)), "avg_net_pct": round(float(w.net.mean() * 100), 3), "avg_R": round(float(R.mean()), 4),
            "win_rate": round(float((w.net > 0).mean()), 3), "profit_factor": round(float(pos / neg), 3) if neg > 0 else None,
            "coins_traded": int(by.size), "coins_positive": int((by > 0).sum()), "coin_share_positive": round(float((by > 0).mean()), 3),
            "worst_trade_pct": round(float(w.net.min() * 100), 2),
            "crash_days_ge5_sum_pct": round(float(day[day["size"] >= 5]["sum"].sum() * 100), 1),
            "other_days_sum_pct": round(float(day[day["size"] < 5]["sum"].sum() * 100), 1),
            "by_quarter_sum_pct": {str(k): round(float(v * 100), 1) for k, v in w.groupby(w.exit_time.dt.to_period("Q")).net.sum().items()},
            "by_symbol_sum_pct": {k: round(float(v * 100), 1) for k, v in by.sort_values().items()}}


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--freeze", action="store_true"); ap.add_argument("--rerun", action="store_true")
    a = ap.parse_args()
    fz = NB / "frozen.json"
    sel = json.loads((NB / "selected.json").read_text())
    if a.freeze:
        fz.write_text(json.dumps({"symbols": sel["selected"], "data_sha256": sel["sha256"], "code_sha256": {c: sha(ROOT / c) for c in CODE},
                                  "wick": P.WICK, "breaker": {"K": K, "W": W}, "period": [START, END], "gates": GATES},
                                 indent=2, ensure_ascii=False)); print("frozen"); return
    out = NB / "report.json"
    if out.exists() and not a.rerun:
        raise SystemExit("已运行过；复现加 --rerun。")
    fr = json.loads(fz.read_text())
    if {c: sha(ROOT / c) for c in CODE} != fr["code_sha256"] or sel["sha256"] != fr["data_sha256"]:
        raise SystemExit("代码或数据与冻结摘要不一致")
    syms = fr["symbols"]
    res = {}
    for thr in (0.0002, 0.001):
        P.WC.TRADE_THROUGH = thr
        parts = []
        for s in syms:
            parts.append(P.wick_trades(s, bars(s), funding(s), START, END, "newbatch"))
        res[thr] = pd.concat(parts, ignore_index=True)
        print("through", thr, "trades", len(res[thr]), flush=True)
    raw = res[0.0002]; nb = breaker(raw, K, W); nb_strict = breaker(res[0.001], K, W)
    old = pd.read_parquet(ROOT / "data" / "trades.parquet")
    old = old[(old.strategy == "WICK") & (old.entry_time >= START)]
    joint = breaker(pd.concat([old, raw], ignore_index=True), K, W)
    s_main = stats(nb); s_strict = stats(nb_strict)
    pf = simulate(nb, {"WICK": 0.05}, START, END)
    rep = {"symbols": syms, "primary_breaker_within_batch": s_main, "no_breaker": stats(raw),
           "strict_fill_0.1pct_with_breaker": s_strict, "portfolio_1x_cap": pf,
           "portfolio_risk_1pct": simulate(nb, {"WICK": 0.01}, START, END),
           "joint_breaker_with_previous_26": {"new_batch_trades": stats(joint[joint.universe == "newbatch"]),
                                              "all_50_coins_portfolio_1x": simulate(joint, {"WICK": 0.05}, START, END),
                                              "previous_26_only_portfolio_1x": simulate(breaker(old, K, W), {"WICK": 0.05}, START, END)}}
    g = [s_main["trades"] >= 150, s_main["avg_R"] >= 0.05, (s_main["profit_factor"] or 0) >= 1.2,
         s_main["coin_share_positive"] >= 0.55, s_strict["avg_net_pct"] > 0,
         pf.get("cagr_pct", -1) > 0 and pf.get("max_dd_pct", 999) <= 35]
    rep["gates"] = dict(zip(fr["gates"], map(bool, g))); rep["passed"] = bool(all(g))
    out.write_text(json.dumps(rep, indent=2, ensure_ascii=False, default=str))
    nb.to_parquet(NB / "trades.parquet", index=False)
    L = ["# 新币一次性检验：插针 + 全市场熔断（参数全部沿用）", "",
         f"- {len(syms)} 个从未用过的币（按 2024Q4 成交额排名选出）：{', '.join(syms)}",
         f"- 期间 {START} → 2026-10-31；熔断：{W} 分钟内已有 ≥{K} 笔插针成交则不接（主方案只在这批币之间执行）", "",
         "## 预登记门槛", "", "| 门槛 | 结果 |", "|---|---|"] + [f"| {k} | {'通过' if v else '未通过'} |" for k, v in rep["gates"].items()]
    L += ["", f"**结论：{'全部通过' if rep['passed'] else '未通过'}**", "", "## 结果", "",
          "| | 交易数 | 每笔净 % | 每笔 R | 胜率 | 盈亏总比 | 盈利币种 | 暴跌日合计 % | 其它日合计 % |", "|---|---|---|---|---|---|---|---|---|"]
    for name, s in (("主方案：熔断", s_main), ("不熔断", rep["no_breaker"]), ("熔断 + 成交需穿过 0.1%", s_strict),
                    ("与之前 26 币合并熔断", rep["joint_breaker_with_previous_26"]["new_batch_trades"])):
        L.append(f"| {name} | {s['trades']} | {s['avg_net_pct']} | {s['avg_R']} | {s['win_rate']} | {s['profit_factor']} | "
                 f"{s['coins_positive']}/{s['coins_traded']} | {s['crash_days_ge5_sum_pct']} | {s['other_days_sum_pct']} |")
    J = rep["joint_breaker_with_previous_26"]
    L += ["", "## 组合（复利；单笔 ≤1 倍资金、总 ≤3 倍）", "", "| 组合 | 年化 % | 总收益 % | 最大回撤 % | 最差月 % |", "|---|---|---|---|---|"]
    for name, r in (("新 24 币，每笔 1 倍资金", pf), ("新 24 币，每笔风险 1%", rep["portfolio_risk_1pct"]),
                    ("之前 26 币，每笔 1 倍资金", J["previous_26_only_portfolio_1x"]), ("全部 50 币，每笔 1 倍资金", J["all_50_coins_portfolio_1x"])):
        L.append(f"| {name} | {r.get('cagr_pct')} | {r.get('total_return_pct')} | {r.get('max_dd_pct')} | {r.get('worst_month_pct')} |")
    L += ["", f"分季度（主方案，逐笔合计 %）：{s_main['by_quarter_sum_pct']}", "", f"分币种（主方案，逐笔合计 %）：{s_main['by_symbol_sum_pct']}", ""]
    (NB / "REPORT.md").write_text("\n".join(L))
    print("\n".join(L))


if __name__ == "__main__":
    main()
