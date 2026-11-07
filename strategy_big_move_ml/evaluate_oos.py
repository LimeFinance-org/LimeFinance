"""第三步：冻结后只运行一次的样本外（test）评估。

- 校验 frozen_selection.json 中记录的数据、模型和代码摘要，不一致则拒绝运行；
- 已存在 OOS 报告时拒绝重跑（--rerun 只用于复现同一份冻结结果，不得据此再调参）；
- 对照组：等权买入持有；同入场/出场时刻、随机方向（检验方向判断是否有价值）。

输出 artifacts/oos_report.json、artifacts/oos_trades.json、artifacts/OOS_REPORT.md
"""
from __future__ import annotations

import argparse
import hashlib
import json

import lightgbm as lgb
import numpy as np
import pandas as pd

import config as C
from backtest import COST_SIDE, max_drawdown
from train import auc_diag, backtest_period, per_symbol, predict_all


def sha(p) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def verify(frozen: dict) -> list[str]:
    bad = []
    if sha(C.DATA_DIR / "dataset.pkl") != frozen["dataset_sha256"]:
        bad.append("dataset.pkl")
    for k, h in frozen["model_sha256"].items():
        if sha(C.ARTIFACT_DIR / "models" / f"{k}.txt") != h:
            bad.append(f"model {k}")
    for name, h in frozen["code_sha256"].items():
        p = C.ROOT / name
        if not p.exists() or sha(p) != h:
            bad.append(name)
    return bad


def buy_and_hold(sym_data: dict) -> dict:
    curves, per = [], {}
    for s, (g, _, _) in sym_data.items():
        g = g[(g.time >= C.TEST_START) & (g.time <= C.TEST_END)]
        r = g.close.to_numpy() / g.open.iloc[0] - 1
        per[s] = round(float(r[-1] * 100), 2)
        curves.append(pd.Series(r, index=g.time.to_numpy()))
    eq = pd.concat(curves, axis=1).ffill().fillna(0).mean(axis=1)
    return {"portfolio_return_pct": round(float(eq.iloc[-1] * 100), 2),
            "portfolio_max_drawdown_pct": round(max_drawdown(eq) * 100, 2), "by_symbol_pct": per}


def random_direction(trades, n_sym: int, sims: int = 2000) -> dict:
    """保持每笔交易的入场/出场时刻不变，只随机方向（不重新模拟止损，属于近似）。"""
    rng = np.random.default_rng(C.RANDOM_SEED)
    raw = np.array([t.side * t.gross for t in trades])        # 多头方向的价格收益
    fund_long = np.array([t.side * t.funding for t in trades])  # 多头方向的资金费
    cost = np.array([t.cost for t in trades])
    actual = sum(t.net for t in trades) / n_sym
    sides = rng.choice([-1, 1], size=(sims, len(trades)))
    sim = ((sides * raw + sides * fund_long - cost).sum(axis=1)) / n_sym
    return {"sims": sims, "actual_portfolio_net_pct": round(actual * 100, 2),
            "random_median_pct": round(float(np.median(sim) * 100), 2),
            "random_p95_pct": round(float(np.quantile(sim, 0.95) * 100), 2),
            "share_random_ge_actual": round(float((sim >= actual).mean()), 4)}


def md_report(rep: dict) -> str:
    s = rep["strategy"]; b = rep["baseline_buy_and_hold"]; r = rep["baseline_random_direction"]
    lines = [
        "# OOS 报告（冻结后一次性运行）", "",
        f"- 区间：{C.TEST_START} → {C.TEST_END}（UTC），币种：{', '.join(C.SYMBOLS)}，周期 {C.INTERVAL}",
        f"- 冻结阈值：开仓 θ_entry = {rep['th_entry']}，平仓 θ_exit = {rep['th_exit']}；dev 是否通过：{rep['dev_passed']}",
        f"- 运行时间：{rep['run_at']}；摘要校验：{'通过' if not rep['hash_mismatch'] else rep['hash_mismatch']}", "",
        "## 策略结果（每币 1/4 资金、1 倍名义、不复利，含手续费 + 滑点 + 资金费）", "",
        "| 指标 | 数值 |", "|---|---|",
    ]
    keys = [("trades", "交易数"), ("trades_per_month", "每月交易"), ("win_rate", "胜率"),
            ("win_rate_95ci", "胜率 95% 区间"), ("avg_net_per_trade_pct", "单笔平均净收益 %"),
            ("avg_win_pct", "平均盈利 %"), ("avg_loss_pct", "平均亏损 %"), ("profit_factor", "Profit Factor"),
            ("sum_gross_pct", "毛收益合计 %（逐笔相加）"), ("sum_cost_pct", "成本合计 %"),
            ("sum_funding_pct", "资金费合计 %"), ("portfolio_net_return_pct", "组合净收益 %"),
            ("portfolio_max_drawdown_pct", "组合最大回撤 %（逐 K 线盯市）"), ("return_over_maxdd", "收益/回撤"),
            ("worst_trade_pct", "最差单笔 %"), ("worst_5pct_avg_pct", "最差 5% 交易平均 %"),
            ("best_trade_pct", "最好单笔 %"), ("avg_hold_hours", "平均持仓小时")]
    for k, name in keys:
        lines.append(f"| {name} | {s.get(k)} |")
    lines += ["", "### 多空拆分", "", "| 方向 | 交易数 | 胜率 | 净收益合计 % |", "|---|---|---|---|"]
    for side, name in (("long", "做多"), ("short", "做空")):
        x = s.get(side, {})
        lines.append(f"| {name} | {x.get('trades')} | {x.get('win_rate')} | {x.get('sum_net_pct')} |")
    lines += ["", "### 分币种", "", "| 币种 | 交易数 | 胜率 | 净收益合计 % |", "|---|---|---|---|"]
    for sym, x in s.get("by_symbol", {}).items():
        lines.append(f"| {sym} | {x['trades']} | {x['win_rate']} | {x['sum_net_pct']} |")
    lines += ["", "### 分季度组合净收益 %", "", "| 季度 | 净收益 % |", "|---|---|"]
    for q, v in s.get("by_quarter_net_pct", {}).items():
        lines.append(f"| {q} | {v} |")
    lines += ["", f"平仓原因：{s.get('exit_reasons')}", "",
              "## 对照组", "",
              f"- 等权买入持有：组合 {b['portfolio_return_pct']}%，最大回撤 {b['portfolio_max_drawdown_pct']}%，"
              f"分币种 {b['by_symbol_pct']}",
              f"- 同时刻随机方向（{r['sims']} 次）：中位数 {r['random_median_pct']}%，95 分位 {r['random_p95_pct']}%；"
              f"随机结果 ≥ 策略的比例 {r['share_random_ge_actual']}", "",
              "## 分类诊断（test 标签事后已知，只用于诊断）", "", f"{rep['classification_auc']}", ""]
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rerun", action="store_true", help="复现已冻结的 OOS（不得据此调参）")
    args = ap.parse_args()
    out_json = C.ARTIFACT_DIR / "oos_report.json"
    if out_json.exists() and not args.rerun:
        raise SystemExit("OOS 已运行过。看过 OOS 后若修改策略，必须换新的未看过区间。复现请加 --rerun。")
    frozen = json.loads((C.ARTIFACT_DIR / "frozen_selection.json").read_text())
    bad = verify(frozen)
    if bad:
        raise SystemExit(f"冻结摘要不一致：{bad}。请恢复冻结版本后再运行。")

    data = pd.read_pickle(C.DATA_DIR / "dataset.pkl")
    feats = frozen["feature_columns"]
    models = {k: lgb.Booster(model_file=str(C.ARTIFACT_DIR / "models" / f"{k}.txt"))
              for k in ("entry", "exit_long", "exit_short")}
    for m in models.values():
        m.best_iteration = 0  # 已按最佳轮数保存
    test = data[(data.time >= C.TEST_START) & (data.time <= C.TEST_END)]
    pr = predict_all(models, test, feats)
    sd = per_symbol(test, pr)
    trades, summ = backtest_period(sd, frozen["th_entry"], frozen["th_exit"], C.TEST_START, C.TEST_END)

    rep = {
        "run_at": pd.Timestamp.utcnow().isoformat(),
        "th_entry": frozen["th_entry"], "th_exit": frozen["th_exit"], "dev_passed": frozen["dev_passed"],
        "hash_mismatch": bad,
        "strategy": summ,
        "baseline_buy_and_hold": buy_and_hold(sd),
        "baseline_random_direction": random_direction(trades, len(sd)),
        "classification_auc": auc_diag(test[test.valid_feat], pr[test.valid_feat]),
        "cost_per_side": COST_SIDE,
    }
    out_json.write_text(json.dumps(rep, indent=2, ensure_ascii=False, default=str))
    tl = [{k: (str(v) if isinstance(v, pd.Timestamp) else v) for k, v in t.__dict__.items()
           if k not in ("i_entry", "i_exit")} for t in trades]
    (C.ARTIFACT_DIR / "oos_trades.json").write_text(json.dumps(tl, indent=1, ensure_ascii=False, default=float))
    (C.ARTIFACT_DIR / "OOS_REPORT.md").write_text(md_report(rep))
    print(md_report(rep))


if __name__ == "__main__":
    main()
