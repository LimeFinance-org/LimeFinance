"""v2 最终检验：冻结配置在两组从未查看的数据上各运行一次。
- 时间留出：原 12 个币，2020-07 → 2021-12；
- 币种留出：14 个新币，2025-01 → 2026-10。
两组都满足 HOLD_GATES 才算通过。已有报告时拒绝重跑（--rerun 仅复现）。
"""
from __future__ import annotations

import argparse
import hashlib
import json

import numpy as np
import pandas as pd

import ema2_config as C
import ema2_data as D2
from ema2_backtest import summarize
from ema2_dev import trades_for


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def evaluate(cfg, syms, group, start, end):
    tr_all, mr_all = [], []
    for sym in syms:
        m1 = D2.load_1m(sym, group); fund = D2.funding(sym, group)
        t = trades_for(sym, m1, fund, [cfg], start, end, group)
        m = trades_for(sym, m1, fund, [cfg], start, end, group, mirror=True)
        tr_all += list(t.values()); mr_all += list(m.values())
    tr = pd.concat(tr_all, ignore_index=True); mr = pd.concat(mr_all, ignore_index=True)
    s = summarize(tr, start, end, full=True); ms = summarize(mr, start, end)
    G = C.HOLD_GATES
    coin_share = float(np.mean([v["pnl_pct"] > 0 for v in s["by_symbol"].values()]))
    gates = {f"交易数 ≥ {G['min_trades']}": s["trades"] >= G["min_trades"],
             f"平均 R ≥ {G['min_avg_R']}": s["avg_R"] >= G["min_avg_R"],
             f"Profit Factor ≥ {G['min_pf']}": (s["profit_factor"] or 0) >= G["min_pf"],
             f"最大回撤 ≤ {G['max_dd_pct']}%": s["portfolio_max_drawdown_pct"] <= G["max_dd_pct"],
             f"盈利币种占比 ≥ {G['min_coin_share_positive']:.0%}": coin_share >= G["min_coin_share_positive"],
             f"平均 R 比反向对照高 ≥ {G['min_R_minus_mirror']}": s["avg_R"] - ms["avg_R"] >= G["min_R_minus_mirror"]}
    return {"period": [start, end], "symbols": syms, "strategy": s, "mirror": ms, "coin_share_positive": round(coin_share, 3),
            "gates": {k: bool(v) for k, v in gates.items()}, "passed": bool(all(gates.values()))}, tr


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--rerun", action="store_true"); a = ap.parse_args()
    out = C.ARTIFACT_DIR_V2 / "holdout_report.json"
    if out.exists() and not a.rerun:
        raise SystemExit("留出检验已运行过。复现加 --rerun；看过之后修改策略必须换新的未看过数据。")
    fr = json.loads((C.ARTIFACT_DIR_V2 / "frozen.json").read_text())
    bad = [f for f, h in fr["code_sha256"].items() if sha(C.ROOT / f) != h]
    if bad:
        raise SystemExit(f"代码与冻结摘要不一致：{bad}")
    cfg = fr["selected"]
    rt, tt = evaluate(cfg, C.SYMBOLS, None, *fr["hold_time"])
    rc, tc = evaluate(cfg, fr["hold_coin_symbols"], "hold_coin", *fr["hold_coin"])
    rep = {"run_at": pd.Timestamp.now("UTC").isoformat(), "selected": cfg, "time_holdout": rt, "coin_holdout": rc,
           "passed": rt["passed"] and rc["passed"]}
    out.write_text(json.dumps(rep, indent=2, ensure_ascii=False, default=str))
    L = ["# v2 最终检验：两组从未查看的数据", "",
         f"冻结配置：{cfg}（止盈固定 = 3 × 止损距离；每笔风险 {C.RISK_PER_TRADE:.1%}）", ""]
    for name, r in (("时间留出：原 12 个币 2020-07 → 2021-12", rt), (f"币种留出：{len(rc['symbols'])} 个新币 2025-01 → 2026-10", rc)):
        s = r["strategy"]
        L += [f"## {name}", "", "| 门槛 | 结果 |", "|---|---|"] + [f"| {k} | {'通过' if v else '未通过'} |" for k, v in r["gates"].items()]
        L += ["", f"**{'通过' if r['passed'] else '未通过'}**", "", "| 指标 | 数值 |", "|---|---|"]
        for q in ("trades", "trades_per_month", "tp_rate", "win_rate", "avg_R", "avg_cost_R", "realized_payoff", "avg_win_R",
                  "avg_loss_R", "profit_factor", "portfolio_net_return_pct", "portfolio_max_drawdown_pct", "portfolio_net_excl_top10_pct",
                  "max_consecutive_losses", "median_stop_pct", "median_hold_hours"):
            L.append(f"| {q} | {s.get(q)} |")
        L += ["", f"反向对照：平均 R {r['mirror'].get('avg_R')}，组合 {r['mirror'].get('portfolio_net_return_pct')}%", "",
              f"按平仓方式：{s['R_by_exit']}", "", f"多：{s['long']}  空：{s['short']}", "",
              f"分币种：{ {k: v['pnl_pct'] for k, v in s['by_symbol'].items()} }", "", f"分季度：{s['by_quarter_pnl_pct']}", ""]
    L += [f"**总结论：{'两组都通过' if rep['passed'] else '未通过'}**", ""]
    (C.ARTIFACT_DIR_V2 / "HOLDOUT_REPORT.md").write_text("\n".join(L))
    print("\n".join(L))


if __name__ == "__main__":
    main()
