"""第三步：冻结后只运行一次的样本外评估（2025-01 → 2026-10）。

- 校验 frozen_selection.json 中的数据、模型、代码摘要；已有报告时拒绝重跑（--rerun 仅复现）；
- 对照：同入场 / 出场时刻随机方向（2000 次）；成本敏感性：滑点每边 0.05%（主结果 0.02%）。

说明：2025-01 → 2026-10 曾被 strategy_big_move_ml（1h 波段策略）用作 OOS。本研究线的问题、标签、
特征、模型和执行周期都不同，设计时没有使用该区间的结果；但这一点应在解读时注明。
输出 artifacts/oos_report.json、artifacts/oos_trades.parquet、artifacts/OOS_REPORT.md
"""
from __future__ import annotations

import argparse
import hashlib
import json

import lightgbm as lgb
import numpy as np
import pandas as pd

import config as C
from train import auc_diag, backtest, load_all, per_symbol, predict_all


def sha(p) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def verify(frozen):
    bad = [f"ds_{s}" for s, h in frozen["dataset_sha256"].items() if sha(C.DATA_DIR / f"ds_{s}.parquet") != h]
    bad += [f"model {k}" for k, h in frozen["model_sha256"].items()
            if sha(C.ARTIFACT_DIR / "models" / f"{k}.txt") != h]
    bad += [n for n, h in frozen["code_sha256"].items() if not (C.ROOT / n).exists() or sha(C.ROOT / n) != h]
    return bad


def random_direction(tr: pd.DataFrame, n_sym: int, sims=2000):
    rng = np.random.default_rng(C.RANDOM_SEED)
    raw = (tr.side * tr.gross).to_numpy(); fl = (tr.side * tr.funding).to_numpy(); cost = tr.cost.to_numpy()
    actual = tr.net.sum() / n_sym
    s = rng.choice([-1, 1], size=(sims, len(tr)))
    sim = (s * raw + s * fl - cost).sum(axis=1) / n_sym
    return {"sims": sims, "actual_pct": round(actual * 100, 2), "random_median_pct": round(float(np.median(sim) * 100), 2),
            "random_p95_pct": round(float(np.quantile(sim, .95) * 100), 2),
            "share_random_ge_actual": round(float((sim >= actual).mean()), 4)}


GATES = [
    ("组合净收益 > 0", lambda s, r, c: s["portfolio_net_return_pct"] > 0),
    ("Profit Factor ≥ 1.2", lambda s, r, c: (s["profit_factor"] or 0) >= 1.2),
    ("最大回撤 ≤ 25%", lambda s, r, c: s["portfolio_max_drawdown_pct"] <= 25),
    ("交易数 ≥ 200", lambda s, r, c: s["trades"] >= 200),
    ("随机方向 ≥ 策略的比例 ≤ 5%", lambda s, r, c: r["share_random_ge_actual"] <= 0.05),
    ("≥ 3/4 币种净收益为正", lambda s, r, c: sum(v["sum_net_pct"] > 0 for v in s["by_symbol"].values()) >= 3),
    ("滑点 0.05% 时组合净收益仍 > 0", lambda s, r, c: c["portfolio_net_return_pct"] > 0),
]


def md(rep):
    s, r, c = rep["strategy"], rep["random_direction"], rep["cost_sensitivity_slip_0.05pct"]
    L = ["# OOS 报告：分钟级急涨急跌开平仓（冻结后一次性运行）", "",
         f"- 区间 {C.TEST_START} → {C.TEST_END}（UTC），{', '.join(C.SYMBOLS)}，1 分钟 K 线",
         f"- 冻结：开仓 θ={rep['th_entry']}，平仓 θ={rep['th_exit']}，止损 {rep['stop_sigma']}σ；dev 通过：{rep['dev_passed']}",
         f"- 摘要校验：{'通过' if not rep['hash_mismatch'] else rep['hash_mismatch']}；运行时间 {rep['run_at']}", "",
         "## 预登记门槛", "", "| 门槛 | 结果 |", "|---|---|"]
    L += [f"| {k} | {'通过' if v else '未通过'} |" for k, v in rep["gates"].items()]
    L += ["", f"**结论：{'全部通过' if all(rep['gates'].values()) else '未通过'}**", "",
          "## 策略结果（每币 1/4 资金、1 倍、不复利；手续费 0.05% + 滑点 0.02% 每边 + 资金费）", "",
          "| 指标 | 数值 |", "|---|---|"]
    for k in ("trades", "trades_per_day", "win_rate", "win_rate_95ci", "avg_net_per_trade_pct", "avg_win_pct",
              "avg_loss_pct", "profit_factor", "sum_gross_pct", "sum_cost_pct", "sum_funding_pct",
              "portfolio_net_return_pct", "portfolio_max_drawdown_pct", "return_over_maxdd", "worst_trade_pct",
              "worst_5pct_avg_pct", "best_trade_pct", "top10_share", "portfolio_net_excl_top10_pct",
              "max_consecutive_losses", "avg_hold_minutes", "median_hold_minutes"):
        L.append(f"| {k} | {s.get(k)} |")
    L += ["", f"多：{s['long']}  空：{s['short']}", "", f"分币种：{s['by_symbol']}", "",
          f"分季度组合净收益 %：{s['by_quarter_net_pct']}", "", f"平仓原因：{s['exit_reasons']}", "",
          "## 对照与敏感性", "",
          f"- 随机方向：中位 {r['random_median_pct']}%，95 分位 {r['random_p95_pct']}%，≥ 策略比例 {r['share_random_ge_actual']}",
          f"- 滑点 0.05%：组合净收益 {c['portfolio_net_return_pct']}%，回撤 {c['portfolio_max_drawdown_pct']}%，PF {c['profit_factor']}",
          f"- 分类诊断（事后标签）：{rep['classification_auc']}", ""]
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--rerun", action="store_true"); a = ap.parse_args()
    out = C.ARTIFACT_DIR / "oos_report.json"
    if out.exists() and not a.rerun:
        raise SystemExit("OOS 已运行过；看过后修改策略必须换新的未看过区间。复现加 --rerun。")
    frozen = json.loads((C.ARTIFACT_DIR / "frozen_selection.json").read_text())
    bad = verify(frozen)
    if bad:
        raise SystemExit(f"冻结摘要不一致：{bad}")
    data = load_all()
    test = data[(data.time >= C.TEST_START) & (data.time <= C.TEST_END)]
    del data
    models = {k: lgb.Booster(model_file=str(C.ARTIFACT_DIR / "models" / f"{k}.txt"))
              for k in ("entry", "exit_long", "exit_short")}
    for m in models.values():
        m.best_iteration = 0
    pr = predict_all(models, test, frozen["feature_columns"])
    sd = per_symbol(test, pr)
    te, tx, sk = frozen["th_entry"], frozen["th_exit"], frozen["stop_sigma"]
    tr, s = backtest(sd, te, tx, sk, C.TEST_START, C.TEST_END, full=True)
    _, c = backtest(sd, te, tx, sk, C.TEST_START, C.TEST_END, full=False, slippage=0.0005)
    r = random_direction(tr, len(sd))
    rep = {"run_at": pd.Timestamp.now("UTC").isoformat(), "th_entry": te, "th_exit": tx, "stop_sigma": sk,
           "dev_passed": frozen["dev_passed"], "hash_mismatch": bad, "strategy": s, "random_direction": r,
           "cost_sensitivity_slip_0.05pct": c, "classification_auc": auc_diag(test, pr)}
    rep["gates"] = {name: bool(fn(s, r, c)) for name, fn in GATES}
    out.write_text(json.dumps(rep, indent=2, ensure_ascii=False, default=str))
    tr.drop(columns=["i_sig"]).to_parquet(C.ARTIFACT_DIR / "oos_trades.parquet", index=False)
    (C.ARTIFACT_DIR / "OOS_REPORT.md").write_text(md(rep))
    print(md(rep))


if __name__ == "__main__":
    main()
