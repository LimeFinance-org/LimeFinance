"""对照实验：提前挂限价单接针尖（纯规则，无模型），在 dev 的 6 个半年折上评估。

每分钟在 收盘价×(1 ∓ k·σ) 挂买/卖单，只对下一根有效；成交后止盈 r×针深、止损 s×针深、最长持仓 H 分钟。
选择规则（预先登记）：配置得分 = 各折 净收益/max(回撤,2%) 的中位数；平滑得分 = 相邻针深 k（含自身）平均；
合格 = 每折交易 ≥ MIN_FOLD_TRADES、≥ MIN_POSITIVE_FOLDS 折为正、合计 > 0。
输出 artifacts/limit_rule_grid.json
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd

import wick_config as W
import wick_data as D
from wick_backtest import run_limit, summarize


def main():
    syms = [s for s in W.SYMBOLS if (W.DATA_DIR / f"bars_{s}.parquet").exists()]
    bars = {s: pd.read_parquet(W.DATA_DIR / f"bars_{s}.parquet") for s in syms}
    fund = {s: D.funding(s) for s in syms}
    for b in bars.values():
        b.query("time <= @pd.Timestamp(@W.DEV_END)", inplace=True); b.reset_index(drop=True, inplace=True)
    rows = {}
    for k in W.DEPTH_K:
        for r in W.TP_FRAC:
            for s in W.STOP_FRAC:
                for H in W.MAX_HOLD:
                    tr = pd.concat([run_limit(bars[x], k, r, s, H, W.DEV_START, W.DEV_END, fund[x]) for x in syms],
                                   ignore_index=True)
                    fs = [summarize(tr[(tr.entry_time >= a) & (tr.entry_time <= b)], len(syms), a, b) for a, b in W.DEV_FOLDS]
                    nets = [f.get("portfolio_net_return_pct", 0) or 0 for f in fs]
                    trades = [f.get("trades", 0) for f in fs]
                    sc = [f["portfolio_net_return_pct"] / max(f["portfolio_max_drawdown_pct"], 2.0) if f.get("trades") else -10.0 for f in fs]
                    allf = summarize(tr, len(syms), W.DEV_START, W.DEV_END, full=True)
                    rows[(k, r, s, H)] = {
                        "k": k, "tp_frac": r, "stop_frac": s, "max_hold": H, "fold_trades": trades, "fold_net_pct": nets,
                        "fold_maxdd_pct": [f.get("portfolio_max_drawdown_pct") for f in fs],
                        "median_score": round(float(np.median(sc)), 3), "sum_net_pct": round(sum(nets), 2),
                        "win_rate": allf.get("win_rate"), "avg_net_pct": allf.get("avg_net_pct"),
                        "avg_gross_pct": round(float(tr.gross.mean() * 100), 4) if len(tr) else None,
                        "avg_cost_pct": round(float(tr.cost.mean() * 100), 4) if len(tr) else None,
                        "worst_day_portfolio_pct": allf.get("worst_day_portfolio_pct"),
                        "exit_reasons": allf.get("exit_reasons"),
                        "eligible": bool(min(trades) >= W.MIN_FOLD_TRADES and sum(n > 0 for n in nets) >= W.MIN_POSITIVE_FOLDS and sum(nets) > 0)}
    K = W.DEPTH_K
    for (k, r, s, H), row in rows.items():
        i = K.index(k)
        row["smoothed_score"] = round(float(np.mean([rows[(K[j], r, s, H)]["median_score"] for j in (i - 1, i, i + 1) if 0 <= j < len(K)])), 3)
    out = sorted(rows.values(), key=lambda x: -x["smoothed_score"])
    (W.ARTIFACT_DIR / "limit_rule_grid.json").write_text(json.dumps(out, indent=1, ensure_ascii=False))
    print("symbols", len(syms), "| eligible", sum(r["eligible"] for r in out), "/", len(out))
    for r in out[:8]:
        print({k: r[k] for k in ("k", "tp_frac", "stop_frac", "max_hold", "fold_trades", "fold_net_pct", "win_rate",
                                 "avg_gross_pct", "avg_cost_pct", "avg_net_pct", "smoothed_score", "eligible")})
    print("-- by depth k (best per k by avg_net_pct):")
    for k in K:
        b = max((r for r in out if r["k"] == k), key=lambda x: x["avg_net_pct"] if x["avg_net_pct"] is not None else -9)
        print(k, {q: b[q] for q in ("tp_frac", "stop_frac", "max_hold", "win_rate", "avg_gross_pct", "avg_net_pct", "sum_net_pct", "worst_day_portfolio_pct")}, "trades", sum(b["fold_trades"]))


if __name__ == "__main__":
    main()
