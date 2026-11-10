"""冻结后只运行一次的样本外评估（2025-01 → 2026-10）。

python ema_oos.py --freeze   # 写 artifacts/frozen.json（按 dev 预登记规则选出的配置、门槛、代码与数据摘要），OOS 前提交
python ema_oos.py            # 校验后运行一次；已有报告时拒绝重跑（--rerun 仅复现）
"""
from __future__ import annotations

import argparse
import hashlib
import json

import numpy as np
import pandas as pd

import ema_config as E
import ema_data as D
from ema_backtest import lag, run, summarize

CODE = ["ema_config.py", "ema_data.py", "ema_backtest.py", "ema_oos.py"]
GATES = ["组合净收益 > 0", "扣成本后平均 R > 0", "Profit Factor ≥ 1.1", "最大回撤 ≤ 35%", "交易数 ≥ 200",
         "平均 R 比反向对照高 ≥ 0.1", "≥ 7/12 币种净收益为正"]


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def hashes():
    return {"code": {c: sha(E.ROOT / c) for c in CODE},
            "klines": {s: sha(D.kline_path(s)) for s in E.SYMBOLS}}


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--freeze", action="store_true"); ap.add_argument("--rerun", action="store_true")
    a = ap.parse_args()
    fz = E.ARTIFACT_DIR / "frozen.json"
    if a.freeze:
        grid = json.loads((E.ARTIFACT_DIR / "dev_grid.json").read_text())
        el = [r for r in grid if r["eligible"]]
        best = max(el, key=lambda r: (r["smoothed_score"], r["median_score"]))
        fz.write_text(json.dumps({"selected": {k: best[k] for k in ("tf", "rule", "stop")}, "dev_row": best,
                                  "gates": GATES, "rr": E.RR, "risk_per_trade": E.RISK_PER_TRADE,
                                  "hashes": hashes()}, indent=2, ensure_ascii=False))
        print("frozen", best["tf"], best["rule"], best["stop"]); return
    out = E.ARTIFACT_DIR / "oos_report.json"
    if out.exists() and not a.rerun:
        raise SystemExit("OOS 已运行过。复现加 --rerun；看过之后修改策略必须换新的未看过数据。")
    fr = json.loads(fz.read_text())
    if fr["hashes"] != hashes():
        raise SystemExit("代码或数据与冻结摘要不一致")
    S = fr["selected"]; mins = E.TIMEFRAMES[S["tf"]]
    parts, mirror, other = [], [], {}
    for sym in E.SYMBOLS:
        m1 = D.load_1m(sym); fund = D.funding(sym)
        for tf, mm in E.TIMEFRAMES.items():
            b = D.indicators(D.resample(m1, mm)); sig = D.signals(b)
            for rule in E.RULES:
                tr = run(sym, m1, b, sig[rule], S["stop"], E.TEST_START, E.TEST_END, mm, fund)
                if (tf, rule) == (S["tf"], S["rule"]):
                    tr["lag"] = lag(b, tr); parts.append(tr)
                    mirror.append(run(sym, m1, b, sig[rule], S["stop"], E.TEST_START, E.TEST_END, mm, fund, side_override=-sig[rule]))
                elif len(tr):
                    other.setdefault(f"{tf}|{rule}|{S['stop']}", []).append(tr)
    tr = pd.concat(parts, ignore_index=True); mr = pd.concat(mirror, ignore_index=True)
    s = summarize(tr, E.TEST_START, E.TEST_END, full=True); ms = summarize(mr, E.TEST_START, E.TEST_END)
    byr = tr.groupby("reason").R.agg(["size", "mean", "sum"]).round(3)
    gates = dict(zip(fr["gates"], [s["portfolio_net_return_pct"] > 0, s["avg_R"] > 0, (s["profit_factor"] or 0) >= 1.1,
                                    s["portfolio_max_drawdown_pct"] <= 35, s["trades"] >= 200, s["avg_R"] - ms["avg_R"] >= 0.1,
                                    sum(v["pnl_pct"] > 0 for v in s["by_symbol"].values()) >= 7]))
    rep = {"run_at": pd.Timestamp.now("UTC").isoformat(), "selected": S, "strategy": s, "mirror": ms,
           "R_by_exit_reason": {k: byr.loc[k].to_dict() for k in byr.index},
           "lag_median_missed": {"all": round(float(tr.lag.median()), 3), "winners": round(float(tr[tr.reason == "tp"].lag.median()), 3)},
           "gates": {k: bool(v) for k, v in gates.items()}, "passed": bool(all(gates.values())),
           "other_configs_report_only": {k: summarize(pd.concat(v, ignore_index=True), E.TEST_START, E.TEST_END) for k, v in other.items()}}
    out.write_text(json.dumps(rep, indent=2, ensure_ascii=False, default=str))
    tr.to_parquet(E.ARTIFACT_DIR / "oos_trades.parquet", index=False)
    L = ["# OOS 报告：EMA 34/60/80/200 均线带 + 3:1 盈亏比（冻结后一次性运行）", "",
         f"- 区间 {E.TEST_START} → {E.TEST_END}，12 个币；配置：{S['tf']} / {S['rule']} / 止损 {S['stop']}；止盈 = 3 × 止损距离",
         f"- 每笔风险 {E.RISK_PER_TRADE:.1%} 总资金，单笔名义上限 {E.MAX_NOTIONAL:g} 倍，不复利；止损止盈在 1 分钟数据上判定", "",
         "## 预登记门槛", "", "| 门槛 | 结果 |", "|---|---|"] + [f"| {k} | {'通过' if v else '未通过'} |" for k, v in rep["gates"].items()]
    L += ["", f"**结论：{'全部通过' if rep['passed'] else '未通过'}**", "", "## 结果", "", "| 指标 | 数值 |", "|---|---|"]
    for k in ("trades", "trades_per_day", "win_rate", "avg_R", "avg_R_gross", "avg_cost_R", "profit_factor", "portfolio_net_return_pct",
              "portfolio_max_drawdown_pct", "portfolio_net_excl_top10_pct", "median_stop_pct", "median_hold_hours",
              "max_consecutive_losses", "worst_trade_R", "best_trade_R"):
        L.append(f"| {k} | {s.get(k)} |")
    L += ["", f"反向对照（同入场点反向）：{ms}", "", f"按平仓方式的 R：{rep['R_by_exit_reason']}", "",
          f"滞后（入场时波段已走过比例，中位数）：{rep['lag_median_missed']}", "",
          f"多：{s['long']}  空：{s['short']}", "", f"分币种：{s['by_symbol']}", "", f"分季度：{s['by_quarter_pnl_pct']}", "",
          "## 其它周期 / 入场方式（同止损方式，仅报告）", "", "| 配置 | 交易数 | 平均 R | 组合净 % | 回撤 % |", "|---|---|---|---|---|"]
    L += [f"| {k} | {v['trades']} | {v['avg_R']} | {v['portfolio_net_return_pct']} | {v['portfolio_max_drawdown_pct']} |"
          for k, v in sorted(rep["other_configs_report_only"].items())]
    (E.ARTIFACT_DIR / "OOS_REPORT.md").write_text("\n".join(L) + "\n")
    print("\n".join(L))


if __name__ == "__main__":
    main()
