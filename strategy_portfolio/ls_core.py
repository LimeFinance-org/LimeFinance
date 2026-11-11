"""多空双向插针（止盈 ≥ 3%）：在向下插针的低点挂买单、向上插针的高点挂卖单。

- 挂单深度 = max(24σ, FLOOR) × 上一分钟收盘价；买单挂在收盘价下方、卖单挂在上方，只对下一分钟有效；
- 止盈 r × 深度（反弹 / 回落方向），止损 s × 深度，最长 H 分钟；每个币同时只持一笔（多或空），平仓后冷却；
- 熔断按方向分开：过去 240 分钟内已有 ≥3 笔同方向成交，则不接这个方向的新单（多单看全市场急跌，空单看全市场急涨）；
- 内核沿用 strategy_wick_reversal.wick_backtest.run_limit（双向挂单，已有测试）。
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd

import mk_data as M
import opt_dev as O
import pf_trades as P
import tp3_dev as T
from pf_sim import breaker
from wick_backtest import run_limit

ROOT = P.ROOT
K_SIGMA = 24.0
BRK_K, BRK_W = 3, 240
DAYS_2025_2026 = 669


def run_ls(df, fund, floor, r, s, H, start, end, through=None):
    import wick_config as WC
    orig_sig, orig_th = df["sigma_pct"].to_numpy().copy(), WC.TRADE_THROUGH
    df["sigma_pct"] = np.maximum(orig_sig, floor / K_SIGMA)
    if through is not None:
        WC.TRADE_THROUGH = through
    try:
        tr = run_limit(df, K_SIGMA, r, s, H, start, end, fund)
        if not len(tr):
            return tr
        i = np.searchsorted(df.time.to_numpy(), tr.entry_time.to_numpy()) - 1
        depth = K_SIGMA * df["sigma_pct"].to_numpy()[i] * df.close.to_numpy()[i]
    finally:
        df["sigma_pct"] = orig_sig; WC.TRADE_THROUGH = orig_th
    tr["stop_pct"] = s * depth / tr.entry_price.to_numpy()
    tr["tp_pct"] = r * depth / tr.entry_price.to_numpy()
    tr["R"] = tr.net / tr.stop_pct
    tr["strategy"] = "WICK"
    return tr[["symbol", "side", "entry_time", "exit_time", "entry_price", "net", "stop_pct", "tp_pct", "R", "reason", "strategy"]]


def apply_breaker(t: pd.DataFrame) -> pd.DataFrame:
    parts = [breaker(t[t.side == sd], BRK_K, BRK_W) for sd in (1, -1) if (t.side == sd).any()]
    return pd.concat(parts).sort_values("entry_time") if parts else t


def load_any(sym, uni):
    if uni == "holdout5":
        d = ROOT / "holdout5" / "data"
        return M._prep(sym, d / f"{sym}_1m.parquet", d / f"{sym}_funding.csv")
    return T.load(sym, uni)


def stats(t, days=None):
    if not len(t):
        return {"trades": 0, "avg_R": 0.0, "sum_R": 0.0}
    t = t.sort_values("exit_time"); R = t.R.to_numpy(); eq = np.concatenate([[0], np.cumsum(R)])
    win = t[t.net > 0]; tp = t[t.reason == "tp"]; pos, neg = t.net[t.net > 0].sum(), -t.net[t.net < 0].sum()
    out = {"trades": int(len(t)), "win_rate": round(float((t.net > 0).mean()), 3), "tp_rate": round(float(len(tp) / len(t)), 3),
           "avg_net_pct": round(float(t.net.mean() * 100), 3), "avg_win_pct": round(float(win.net.mean() * 100), 2) if len(win) else None,
           "avg_loss_pct": round(float(t.net[t.net <= 0].mean() * 100), 2) if (t.net <= 0).any() else None,
           "min_tp_net_pct": round(float(tp.net.min() * 100), 2) if len(tp) else None,
           "share_of_wins_above_3pct": round(float((win.net > 0.03).mean()), 3) if len(win) else None,
           "avg_R": round(float(R.mean()), 4), "sum_R": round(float(R.sum()), 1),
           "maxdd_R": round(float(np.max(np.maximum.accumulate(eq) - eq)), 1),
           "profit_factor": round(float(pos / neg), 3) if neg > 0 else None, "worst_trade_pct": round(float(t.net.min() * 100), 1)}
    if days:
        d = t.groupby(t.entry_time.dt.date).size()
        out.update(per_day=round(len(t) / days, 2), share_days_with_trade=round(len(d) / days, 3),
                   share_days_ge10=round(float((d >= 10).sum() / days), 3))
    return out


def dev_sets():
    u = T.dev_sets() + [(s, "holdout4", "2025-01-01") for s in json.loads((ROOT / "holdout4" / "selected.json").read_text())["selected"]]
    return u
