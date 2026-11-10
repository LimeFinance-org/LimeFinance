"""成交假设敏感性：插针挂单需被价格穿过 0.02%（主假设）/ 0.1% / 0.2% 才算成交；另加止损滑点加倍。
其余同 pf_report（熔断 3 笔 / 240 分钟，单笔名义 ≤1 倍、总名义 ≤3 倍）。输出 artifacts/fill_sensitivity.json"""
import json

import pandas as pd

import pf_trades as P
from pf_sim import breaker, simulate

rows = {}
for thr in (0.0002, 0.001, 0.002):
    P.WC.TRADE_THROUGH = thr
    parts = []
    for s in P.ORIG:
        b = pd.read_parquet(P.WC.DATA_DIR / f"bars_{s}.parquet")
        parts.append(P.wick_trades(s, b, P.WD.funding(s), "2022-01-08", "2026-10-31 23:59", "orig12"))
    for s in P.NEW:
        parts.append(P.wick_trades(s, P.wick_bars_new(s), P.D2.funding(s, "hold_coin"), "2025-01-01", "2026-10-31 23:59", "new14"))
    w = breaker(pd.concat(parts, ignore_index=True), 3, 240)
    for slip_extra in (0.0, 0.0005):
        x = w.copy()
        x.loc[x.reason.isin(["stop", "stop_gap", "stop_fillbar"]), "net"] -= slip_extra
        key = f"穿过{thr:.2%}|止损额外滑点{slip_extra:.2%}"
        o = x[x.universe == "orig12"]
        rows[key] = {"avg_net_pct_orig12": round(o.net.mean() * 100, 3), "trades_orig12": len(o),
                     "orig12_2022_2026@1x": simulate(o, {"WICK": 0.05}, "2022-03-13", "2026-10-31 23:59"),
                     "26coins_2025_2026@1x": simulate(x[x.entry_time >= "2025-01-01"], {"WICK": 0.05}, "2025-01-01", "2026-10-31 23:59")}
        print(key, rows[key]["avg_net_pct_orig12"], {k: (v["cagr_pct"], v["max_dd_pct"]) for k, v in rows[key].items() if isinstance(v, dict)}, flush=True)
json.dump(rows, open("artifacts/fill_sensitivity.json", "w"), indent=1, ensure_ascii=False)
