"""初筛（已用过的数据：2025–26 全部 286 个币 + 原 12 币 2022–24）：插针多单 方案 C vs 补仓 / 减仓变体。熔断 3 笔 / 240 分钟（按每笔开始时间）。"""
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "strategy_portfolio"))
import combo as K  # noqa: E402
import ls_core as L  # noqa: E402
import wick_config as WC  # noqa: E402
from pf_sim import breaker  # noqa: E402
from run_all import universe  # noqa: E402
from wick_backtest import _masks  # noqa: E402

#         m    a    p    f    r2   r    s
V = {"C 原方案":            (0, 0, 0, 0, 0, 0.8, 1.0),
     "补仓 1.5×深度 等量":   (1.5, 1, 0, 0, 0, 0.8, 1.0),
     "补仓 1.5×深度 2 倍":   (1.5, 2, 0, 0, 0, 0.8, 1.0),
     "补仓 2×深度 2 倍":     (2.0, 2, 0, 0, 0, 0.8, 1.0),
     "减仓 0.5 处平一半→1.2": (0, 0, 0.5, 0.5, 1.2, 0.8, 1.0),
     "减仓 0.4 处平一半→0.8": (0, 0, 0.4, 0.5, 0.8, 0.8, 1.0)}


def main():
    jobs = [(s, u, "2025-01-01", "2026-10-31 23:59") for s, u in universe()]
    jobs += [(s, "orig12", "2022-03-13", "2024-12-31 23:59") for s in L.P.ORIG]
    rows = []
    for sym, uni, a_, z_ in jobs:
        df, _ = L.load_any(sym, uni)
        in_rng, nxt_ok = _masks(df, a_, z_)
        ok = df["valid_feat"].to_numpy() & in_rng
        dep = np.maximum(24.0 * df["sigma_pct"].to_numpy(), 0.05)
        args = (df.open.to_numpy(), df.high.to_numpy(), df.low.to_numpy(), df.close.to_numpy(), dep, ok, nxt_ok)
        for name, v in V.items():
            t0, t1, ad, R, net = K.kernel(*args, *v, 120, WC.COOLDOWN_BARS)
            if len(t0):
                rows.append(pd.DataFrame({"variant": name, "symbol": sym, "entry_time": df.time.to_numpy()[t0], "exit_time": df.time.to_numpy()[t1],
                                          "added": ad, "R": R, "net": net, "period": "2022-24" if a_ < "2025" else "2025-26"}))
    t = pd.concat(rows, ignore_index=True); t["strategy"] = "WICK"; t["stop_pct"] = 1.0
    t.to_parquet(ROOT / "artifacts" / "combo_dev_trades.parquet", index=False)
    out = {}
    for name in V:
        x = t[t.variant == name]
        b = pd.concat([breaker(x[x.period == p], 3, 240) for p in ("2022-24", "2025-26")]).sort_values("exit_time")
        R = b.R.to_numpy(); eq = np.concatenate([[0], np.cumsum(R)]); dd = float(np.max(np.maximum.accumulate(eq) - eq))
        out[name] = {"trades": int(len(b)), "win_rate": round(float((b.R > 0).mean()), 3), "avg_R": round(float(R.mean()), 4),
                     "sum_R": round(float(R.sum()), 1), "maxdd_R": round(dd, 1), "sumR_over_dd": round(float(R.sum() / max(dd, 1)), 2),
                     "share_added": round(float(b.added.mean()), 3),
                     "avg_R_when_added": round(float(b.R[b.added == 1].mean()), 3) if b.added.any() else None,
                     "by_period_avg_R": b.groupby("period").R.mean().round(3).to_dict()}
        print(name, out[name], flush=True)
    (ROOT / "artifacts" / "combo_dev_summary.json").write_text(json.dumps(out, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
