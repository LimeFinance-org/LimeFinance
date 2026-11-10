"""v2 dev 网格（2022-02 → 2024-12，原 12 个币，6 个半年折）与预登记选择。
--freeze：把选中配置、留出门槛、代码与数据摘要写入 artifacts/v2/frozen.json（运行留出检验前提交）。
"""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json

import numpy as np
import pandas as pd

import ema2_config as C
import ema2_data as D2
import ema_data as D
from ema2_backtest import run, summarize

DIMS = ["tf", "entry", "stop", "htf", "be"]


def configs():
    for tf, en, st, hf, be in itertools.product(C.TIMEFRAMES_V2, C.ENTRIES, C.STOPS_V2, C.HTF, C.BREAKEVEN):
        yield {"tf": tf, "entry": en, "stop": st, "htf": hf, "be": be}


def key(c):
    return tuple(c[d] for d in DIMS)


def trades_for(sym, m1, fund, cfgs, start, end, group=None, mirror=False):
    out = {}
    for tf in {c["tf"] for c in cfgs}:
        mins = C.TIMEFRAMES_V2[tf]
        b = D.indicators(D.resample(m1, mins)); ent = D2.entries(b); hf = D2.daily_filter(m1, b)
        for c in [c for c in cfgs if c["tf"] == tf]:
            s0, lim = ent[c["entry"]]
            f = hf[c["htf"]]
            side = np.where((f == 9) | (f == s0), s0, 0).astype(np.int8)
            if mirror:
                side = (-side).astype(np.int8)
            ref = np.where(np.isnan(lim), b["close"].to_numpy(), lim)
            dist, sabs = D2.stops(b, side if not mirror else -side, ref, c["stop"])
            if mirror and c["stop"] == "ema80":   # 反向对照：用同样的止损距离，方向相反
                dist, sabs = dist, np.full(len(b), np.nan)
            tr = run(sym, m1, b, side, lim, dist, sabs, start, end, mins, c["be"], fund)
            if len(tr):
                out[key(c)] = tr
    return out


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--freeze", action="store_true"); a = ap.parse_args()
    C.ARTIFACT_DIR_V2.mkdir(parents=True, exist_ok=True)
    cfgs = list(configs()); allt = {}
    for sym in C.SYMBOLS:
        m1 = D2.load_1m(sym); fund = D2.funding(sym)
        for k, tr in trades_for(sym, m1, fund, cfgs, C.DEV_START, C.DEV_END).items():
            allt.setdefault(k, []).append(tr)
        print(sym, "done", flush=True)
    rows = {}
    for c in cfgs:
        k = key(c)
        if k not in allt:
            continue
        tr = pd.concat(allt[k], ignore_index=True)
        fs = [summarize(tr[(tr.entry_time >= x) & (tr.entry_time <= y)], x, y) for x, y in C.DEV_FOLDS]
        al = summarize(tr, C.DEV_START, C.DEV_END, full=True)
        nets = [f.get("portfolio_net_return_pct", 0) or 0 for f in fs]; nt = [f.get("trades", 0) for f in fs]
        sc = [f["portfolio_net_return_pct"] / max(f["portfolio_max_drawdown_pct"], 2.0) if f.get("trades") else -10.0 for f in fs]
        rows[k] = {**c, "fold_trades": nt, "fold_net_pct": nets, "fold_avg_R": [f.get("avg_R") for f in fs],
                   "score": round(float(np.median(sc)), 3), "sum_net_pct": round(sum(nets), 2),
                   **{q: al.get(q) for q in ("trades", "tp_rate", "win_rate", "avg_R", "avg_cost_R", "realized_payoff",
                                             "portfolio_max_drawdown_pct", "profit_factor", "median_stop_pct", "max_consecutive_losses")},
                   "coins_positive": int(sum(v["pnl_pct"] > 0 for v in al["by_symbol"].values())),
                   "R_by_exit": al["R_by_exit"],
                   "eligible": bool(min(nt) >= C.MIN_FOLD_TRADES_V2 and sum(n > 0 for n in nets) >= C.MIN_POSITIVE_FOLDS_V2
                                    and sum(nets) > 0 and al["avg_R"] >= C.MIN_AVG_R)}
    for k, r in rows.items():
        nb = [rows[kk]["avg_R"] for kk in rows if sum(x != y for x, y in zip(k, kk)) == 1]
        r["neighbor_median_avg_R"] = round(float(np.median(nb)), 4) if nb else None
    ranked = sorted(rows.values(), key=lambda r: -r["score"])
    sel = next((r for r in ranked if r["eligible"] and (r["neighbor_median_avg_R"] or -1) > 0), None)
    (C.ARTIFACT_DIR_V2 / "dev_grid.json").write_text(json.dumps(ranked, indent=1, ensure_ascii=False, default=str))
    print("eligible", sum(r["eligible"] for r in ranked), "/", len(ranked),
          "| eligible & neighbors positive", sum(r["eligible"] and (r["neighbor_median_avg_R"] or -1) > 0 for r in ranked))
    print("tf entry stop htf be | trades tp% avgR cost payoff | fold_net | DD PF coins+ | nbR score elig")
    for r in ranked[:20]:
        print(r["tf"], r["entry"], r["stop"], r["htf"], r["be"], "|", r["trades"], r["tp_rate"], r["avg_R"], r["avg_cost_R"],
              r["realized_payoff"], "|", r["fold_net_pct"], "|", r["portfolio_max_drawdown_pct"], r["profit_factor"],
              r["coins_positive"], "|", r["neighbor_median_avg_R"], r["score"], r["eligible"])
    for dim in DIMS:
        print("avg R by", dim, {v: round(float(np.mean([r["avg_R"] for r in ranked if r[dim] == v])), 4)
                                for v in dict.fromkeys(r[dim] for r in ranked)})
    print("SELECTED", {d: sel[d] for d in DIMS} if sel else None)
    if a.freeze and sel:
        code = ["ema_config.py", "ema_data.py", "ema2_config.py", "ema2_data.py", "ema2_backtest.py", "ema2_dev.py", "ema2_holdout.py"]
        man = json.loads((C.DATA_DIR / "holdout_manifest.json").read_text())
        (C.ARTIFACT_DIR_V2 / "frozen.json").write_text(json.dumps({
            "selected": {d: sel[d] for d in DIMS}, "dev_row": sel, "hold_gates": C.HOLD_GATES,
            "hold_time": C.HOLD_TIME, "hold_coin": C.HOLD_COIN,
            "hold_coin_symbols": sorted(s for s, v in man["hold_coin"].items() if v.get("rows") and not
                                        [m for m in v["missing_months"] if m >= "2024-09"]),
            "code_sha256": {f: sha(C.ROOT / f) for f in code}}, indent=2, ensure_ascii=False, default=str))
        print("frozen")


if __name__ == "__main__":
    main()
