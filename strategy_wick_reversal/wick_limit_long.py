"""dev 诊断：只接下插针（只做多）在不同针深下的表现，按天聚合算 t 值；另算悲观成本。只用 2022–2024。"""
import json

import numpy as np
import pandas as pd

import wick_config as W
import wick_data as D
from wick_backtest import run_limit

syms = [s for s in W.SYMBOLS if (W.DATA_DIR / f"bars_{s}.parquet").exists()]
bars = {}
for s in syms:
    b = pd.read_parquet(W.DATA_DIR / f"bars_{s}.parquet")
    bars[s] = b[b.time <= pd.Timestamp(W.DEV_END)].reset_index(drop=True)
fund = {s: D.funding(s) for s in syms}
N = len(syms); out = {}
for k in (16.0, 20.0, 24.0, 28.0, 32.0, 40.0, 48.0):
    for r, s, H in ((0.8, 1.0, 120), (0.5, 1.0, 120), (0.8, 0.5, 120)):
        tr = pd.concat([run_limit(bars[x], k, r, s, H, W.DEV_START, W.DEV_END, fund[x]) for x in syms], ignore_index=True)
        tr = tr[tr.side == 1]
        stopped = tr.reason.isin(["stop", "stop_gap", "stop_fillbar"]).to_numpy(); tp = (tr.reason == "tp").to_numpy()
        pess = tr.net - tp * (W.TAKER_FEE - W.MAKER_FEE) - stopped * 0.001
        daily = tr.set_index("entry_time").net.resample("1D").sum(); daily = daily[daily != 0]
        folds = [round(float(tr[(tr.entry_time >= a) & (tr.entry_time <= b)].net.sum() / N * 100), 2) for a, b in W.DEV_FOLDS]
        eq = np.concatenate([[0], np.cumsum(tr.sort_values("exit_time").net.to_numpy()) / N])
        out[f"k{int(k)}_r{r}_s{s}"] = {
            "trades": len(tr), "active_days": len(daily), "win": round(float((tr.net > 0).mean()), 3),
            "avg_net_pct": round(float(tr.net.mean() * 100), 3), "avg_net_pessimistic_pct": round(float(pess.mean() * 100), 3),
            "t_by_day": round(float(daily.mean() / daily.std(ddof=1) * np.sqrt(len(daily))), 2),
            "sum_pct": round(float(tr.net.sum() / N * 100), 2), "maxdd_pct": round(float(np.max(np.maximum.accumulate(eq) - eq) * 100), 2),
            "fold_net_pct": folds, "pos_folds": sum(f > 0 for f in folds),
            "worst_trade_pct": round(float(tr.net.min() * 100), 2),
            "by_symbol_positive": int(sum(g.net.sum() > 0 for _, g in tr.groupby("symbol")))}
        print(f"k{int(k)}_r{r}_s{s}", out[f"k{int(k)}_r{r}_s{s}"])
(W.ARTIFACT_DIR / "limit_long_only_dev.json").write_text(json.dumps(out, indent=1))
