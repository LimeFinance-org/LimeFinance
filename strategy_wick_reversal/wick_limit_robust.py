"""挂单接针（对照）在 dev 上的稳健性检查：成交假设、成本、更深的针、拆分与集中度。只用 2022–2024。"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd

import wick_config as W
import wick_data as D
from wick_backtest import run_limit, summarize

syms = [s for s in W.SYMBOLS if (W.DATA_DIR / f"bars_{s}.parquet").exists()]
bars = {}
for s in syms:
    b = pd.read_parquet(W.DATA_DIR / f"bars_{s}.parquet")
    bars[s] = b[b.time <= pd.Timestamp(W.DEV_END)].reset_index(drop=True)
fund = {s: D.funding(s) for s in syms}
N = len(syms)


def run(k, r=0.8, s=1.0, H=120, through=None):
    old = W.TRADE_THROUGH
    if through is not None:
        W.TRADE_THROUGH = through
    tr = pd.concat([run_limit(bars[x], k, r, s, H, W.DEV_START, W.DEV_END, fund[x]) for x in syms], ignore_index=True)
    W.TRADE_THROUGH = old
    return tr


def line(tr, net=None):
    net = tr.net if net is None else net
    t = tr.assign(net=net)
    folds = [round(float(t[(t.entry_time >= a) & (t.entry_time <= b)].net.sum() / N * 100), 2) for a, b in W.DEV_FOLDS]
    return {"trades": len(t), "win": round(float((t.net > 0).mean()), 3), "avg_net_pct": round(float(t.net.mean() * 100), 3),
            "sum_pct": round(float(t.net.sum() / N * 100), 2), "fold_net_pct": folds, "pos_folds": sum(f > 0 for f in folds)}


out = {}
base = run(32.0)
out["base_k32_r0.8_s1.0_H120"] = line(base)
# (a) 成交假设：必须被穿过更深才算成交
for th in (0.001, 0.002, 0.005):
    out[f"trade_through_{th}"] = line(run(32.0, through=th))
# (b) 成本加重：止盈也按 taker；止损滑点 0.15%；两者同时
stopped = base.reason.isin(["stop", "stop_gap", "stop_fillbar"]).to_numpy()
tp = (base.reason == "tp").to_numpy()
out["tp_as_taker"] = line(base, base.net - tp * (W.TAKER_FEE - W.MAKER_FEE))
out["stop_slip_0.15pct"] = line(base, base.net - stopped * 0.001)
out["both_pessimistic"] = line(base, base.net - tp * (W.TAKER_FEE - W.MAKER_FEE) - stopped * 0.001)
# (c) 更深的针
for k in (20.0, 24.0, 28.0, 32.0, 40.0, 48.0, 64.0):
    out[f"k{int(k)}"] = line(run(k))
# (d) 拆分与集中度
out["by_side"] = {("long" if sd == 1 else "short"): line(g) for sd, g in base.groupby("side")}
out["by_symbol"] = {s: {"trades": len(g), "win": round(float((g.net > 0).mean()), 3), "sum_net_pct": round(float(g.net.sum() * 100), 2)}
                    for s, g in base.groupby("symbol")}
srt = np.sort(base.net.to_numpy())[::-1]
full = summarize(base, N, W.DEV_START, W.DEV_END, full=True)
out["concentration"] = {"top10_share": round(float(srt[:10].sum() / srt.sum()), 3),
                        "sum_excl_top10_pct": round(float((srt.sum() - srt[:10].sum()) / N * 100), 2),
                        "worst_trade_pct": full["worst_trade_pct"], "worst_day_portfolio_pct": full["worst_day_portfolio_pct"],
                        "max_consecutive_losses": full["max_consecutive_losses"], "median_hold_min": full["median_hold_minutes"],
                        "exit_reasons": full["exit_reasons"], "avg_win_pct": full["avg_win_pct"], "avg_loss_pct": full["avg_loss_pct"]}
# 同一分钟多个币同时成交（系统性砸盘）的比例
base["m"] = base.entry_time.dt.floor("5min")
cl = base.groupby("m").size()
out["clustering"] = {"share_trades_in_clusters_ge3": round(float(cl[cl >= 3].sum() / len(base)), 3),
                     "max_simultaneous": int(cl.max()),
                     "avg_net_pct_clustered": round(float(base[base.m.map(cl) >= 3].net.mean() * 100), 3),
                     "avg_net_pct_isolated": round(float(base[base.m.map(cl) < 3].net.mean() * 100), 3)}
(W.ARTIFACT_DIR / "limit_robustness_dev.json").write_text(json.dumps(out, indent=1, ensure_ascii=False))
for k, v in out.items():
    print(k, v)
