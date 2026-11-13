"""v4 一次性检验：冻结配置在 83 个从未跑过均线策略的币上（strategy_portfolio/holdout5，2025-01 → 2026-10）。
门槛（预先登记）：交易 ≥ 200、每笔 R ≥ 0.05、PF ≥ 1.15、最大回撤 ≤ 30%、盈利币种 ≥ 55%、每笔 R 比反向对照高 ≥ 0.10。
已有报告时拒绝重跑（--rerun 仅复现）。"""
from __future__ import annotations

import argparse
import json

import numpy as np
import pandas as pd

import ema4_backtest as B  # noqa: F401
import ema_config as E
from ema2_backtest import summarize
from ema4_dev import OUT, sha, trades_for

H5 = E.ROOT.parent / "strategy_portfolio" / "holdout5" / "data"
START, END = "2025-01-01", "2026-10-31 23:59"


def load(sym):
    m1 = pd.read_parquet(H5 / f"{sym}_1m.parquet", columns=["open_time", "open", "high", "low", "close", "volume"]).reset_index(drop=True)
    m1["contig"] = m1.open_time.diff().fillna(E.BAR_MS).eq(E.BAR_MS)
    fp = H5 / f"{sym}_funding.csv"; fund = None
    if fp.exists():
        fund = pd.read_csv(fp).dropna(); fund["time"] = fund["time"].astype("int64"); fund = fund.sort_values("time").reset_index(drop=True)
    return m1, fund


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--rerun", action="store_true"); a = ap.parse_args()
    out = OUT / "holdout_report.json"
    if out.exists() and not a.rerun:
        raise SystemExit("已运行过；复现加 --rerun。")
    fr = json.loads((OUT / "frozen.json").read_text())
    if {f: sha(E.ROOT / f) for f in fr["code_sha256"]} != fr["code_sha256"]:
        raise SystemExit("代码与冻结摘要不一致")
    cfg = fr["selected"]; ts, ms = [], []
    for s in fr["holdout_symbols"]:
        m1, fund = load(s)
        ts += list(trades_for(s, m1, fund, [cfg], START, END).values()); ms += list(trades_for(s, m1, fund, [cfg], START, END, mirror=True).values())
    tr = pd.concat(ts, ignore_index=True); mr = pd.concat(ms, ignore_index=True)
    st = summarize(tr, START, END, full=True); sm = summarize(mr, START, END)
    share = float(np.mean([v["pnl_pct"] > 0 for v in st["by_symbol"].values()]))
    g = {"交易数 ≥ 200": st["trades"] >= 200, "每笔 R ≥ 0.05": st["avg_R"] >= 0.05, "PF ≥ 1.15": (st["profit_factor"] or 0) >= 1.15,
         "最大回撤 ≤ 30%": st["portfolio_max_drawdown_pct"] <= 30, "盈利币种 ≥ 55%": share >= 0.55,
         "每笔 R 比反向对照高 ≥ 0.10": st["avg_R"] - sm["avg_R"] >= 0.10}
    rep = {"selected": cfg, "strategy": st, "mirror": sm, "coin_share_positive": round(share, 3), "gates": {k: bool(v) for k, v in g.items()},
           "passed": bool(all(g.values()))}
    out.write_text(json.dumps(rep, indent=2, ensure_ascii=False, default=str))
    print(json.dumps({k: rep[k] for k in ("selected", "gates", "passed", "coin_share_positive")}, ensure_ascii=False))
    print({k: st.get(k) for k in ("trades", "trades_per_month", "win_rate", "avg_R", "avg_cost_R", "realized_payoff", "profit_factor",
                                   "portfolio_net_return_pct", "portfolio_max_drawdown_pct", "median_stop_pct", "median_hold_hours")})
    print("mirror", sm)


if __name__ == "__main__":
    main()
