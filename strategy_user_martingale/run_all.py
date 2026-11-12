"""在 2025-01 → 2026-10 全部可用币上运行复现的用户策略。输出 artifacts/replica_trades.parquet、artifacts/replica_summary.json"""
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "strategy_portfolio"))
import ls_core as L  # noqa: E402
import replica as R  # noqa: E402

START, END = "2025-01-01", "2026-10-31 23:59"


def universe():
    u = [(s, uni) for s, uni, _ in L.dev_sets() if uni != "time2021"]
    u += [(s, "holdout5") for s in json.loads((L.ROOT / "holdout5" / "selected.json").read_text())["selected"]]
    return [(s, x) for s, x in dict.fromkeys(u) if not any(k in s for k in ("BTC", "SOL", "USDC"))]


def main():
    (ROOT / "artifacts").mkdir(exist_ok=True)
    parts = []
    for sym, uni in universe():
        df, _ = L.load_any(sym, uni)
        tr = R.run_symbol(df[["open_time", "open", "high", "low", "close"]], START, END)
        if len(tr):
            parts.append(tr.assign(symbol=sym))
    t = pd.concat(parts, ignore_index=True).sort_values("close_time")
    t.to_parquet(ROOT / "artifacts" / "replica_trades.parquet", index=False)
    eq = t.net_usdt.cumsum().to_numpy(); dd = float(np.max(np.maximum.accumulate(np.concatenate([[0], eq])) - np.concatenate([[0], eq])))
    by_adds = t.groupby("adds").agg(legs=("net_usdt", "size"), win_rate=("net_usdt", lambda x: round(float((x > 0).mean()), 3)),
                                    avg_net=("net_usdt", "mean"), sum_net=("net_usdt", "sum")).round(2)
    by_reason = t.groupby("reason").agg(legs=("net_usdt", "size"), avg_net=("net_usdt", "mean"), sum_net=("net_usdt", "sum")).round(2)
    # 同时占用的名义（按每条腿的最大名义，偏保守）
    ev = pd.concat([pd.DataFrame({"t": t.open_time, "d": t.max_notional}), pd.DataFrame({"t": t.close_time, "d": -t.max_notional})]).sort_values("t")
    conc = ev.d.cumsum()
    m = t.groupby(t.close_time.dt.to_period("M")).net_usdt.sum()
    out = {"coins": int(t.symbol.nunique()), "legs": int(len(t)), "net_usdt": round(float(t.net_usdt.sum()), 1),
           "gross_usdt": round(float(t.gross_usdt.sum()), 1), "fee_usdt": round(float(t.fee_usdt.sum()), 1),
           "win_rate": round(float((t.net_usdt > 0).mean()), 3), "avg_win_usdt": round(float(t.net_usdt[t.net_usdt > 0].mean()), 2),
           "avg_loss_usdt": round(float(t.net_usdt[t.net_usdt <= 0].mean()), 2), "max_drawdown_usdt": round(dd, 1),
           "peak_concurrent_notional_usdt": round(float(conc.max()), 0), "median_concurrent_notional_usdt": round(float(conc.median()), 0),
           "legs_per_day": round(len(t) / 669, 1), "positive_months": f"{int((m > 0).sum())}/{len(m)}",
           "by_adds": by_adds.to_dict("index"), "by_reason": by_reason.to_dict("index"),
           "monthly_net_usdt": {str(k): round(float(v), 1) for k, v in m.items()},
           "worst_coins_usdt": t.groupby("symbol").net_usdt.sum().sort_values().head(8).round(1).to_dict(),
           "best_coins_usdt": t.groupby("symbol").net_usdt.sum().sort_values().tail(5).round(1).to_dict(),
           "coins_positive": f"{int((t.groupby('symbol').net_usdt.sum() > 0).sum())}/{t.symbol.nunique()}"}
    (ROOT / "artifacts" / "replica_summary.json").write_text(json.dumps(out, indent=1, ensure_ascii=False, default=str))
    for k, v in out.items():
        print(k, v)


if __name__ == "__main__":
    main()
