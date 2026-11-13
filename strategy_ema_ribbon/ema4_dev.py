"""v4 dev 网格（原 12 个币，2022-02 → 2024-12，6 个半年折）与预登记选择；--freeze 写 artifacts/v4/frozen.json。

网格：入场周期 {3m, 5m, 15m} × 信号 {R1_align 四线刚排列, R2_pullback 回踩 EMA34 收回} × 初始止损 {2, 4}×ATR(入场周期)
      × 出场 {tp3R, flip1m, trail1m, tp3R_flip}，共 48 个；多空都做；每笔风险 0.5%。
合格（预先登记）：每折交易 ≥ 20、≥ 4/6 折净收益为正、全期每笔 R ≥ 0.05；
得分 = 6 折 净收益/max(回撤, 2%) 的中位数；合格者按得分排序，取第一个“只改一个维度的相邻配置每笔 R 中位数 > 0”的配置。
无合格者 → dev 未通过，不运行留出检验。
"""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json

import numpy as np
import pandas as pd

import ema2_data as D2
import ema4_backtest as B
import ema_config as E
import ema_data as D
from ema2_backtest import summarize

TFS = {"3m": 3, "5m": 5, "15m": 15}
ENTRIES = ["R1_align", "R2_pullback"]
STOPS = [2.0, 4.0]
DIMS = ["tf", "entry", "stop", "exit"]
OUT = E.ARTIFACT_DIR / "v4"


def configs():
    for tf, en, st, ex in itertools.product(TFS, ENTRIES, STOPS, B.EXITS):
        yield {"tf": tf, "entry": en, "stop": st, "exit": ex}


def key(c):
    return tuple(c[d] for d in DIMS)


def trades_for(sym, m1, fund, cfgs, start, end, mirror=False):
    P = B.prepare_1m(m1); out = {}
    for tf in dict.fromkeys(c["tf"] for c in cfgs):
        b = D.indicators(D.resample(m1, TFS[tf])); sig = D.signals(b); atr = b["atr"].to_numpy()
        for c in [c for c in cfgs if c["tf"] == tf]:
            side = sig[c["entry"]] * (-1 if mirror else 1)
            tr = B.run(sym, P, b, side.astype(np.int8), c["stop"] * atr, c["exit"], start, end, TFS[tf], fund)
            if len(tr):
                out[key(c)] = tr
    return out


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--freeze", action="store_true"); a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    cfgs = list(configs()); allt = {}
    for sym in E.SYMBOLS:
        m1 = D2.load_1m(sym); m1 = m1[m1.open_time >= pd.Timestamp("2021-12-01").value // 1_000_000].reset_index(drop=True)
        for k, tr in trades_for(sym, m1, D2.funding(sym), cfgs, E.DEV_START, E.DEV_END).items():
            allt.setdefault(k, []).append(tr)
        print(sym, flush=True)
    rows = {}
    for c in cfgs:
        k = key(c)
        if k not in allt:
            continue
        tr = pd.concat(allt[k], ignore_index=True)
        fs = [summarize(tr[(tr.entry_time >= x) & (tr.entry_time <= y)], x, y) for x, y in E.DEV_FOLDS]
        al = summarize(tr, E.DEV_START, E.DEV_END, full=True)
        nets = [f.get("portfolio_net_return_pct", 0) or 0 for f in fs]; nt = [f.get("trades", 0) for f in fs]
        sc = [f["portfolio_net_return_pct"] / max(f["portfolio_max_drawdown_pct"], 2.0) if f.get("trades") else -10.0 for f in fs]
        win = tr[tr.net > 0]
        rows[k] = {**c, "trades": al["trades"], "per_day": round(al["trades"] / 12 / 1065, 2), "win_rate": al["win_rate"],
                   "avg_R": al["avg_R"], "avg_cost_R": al["avg_cost_R"], "realized_payoff": al["realized_payoff"],
                   "avg_win_pct": round(float(win.net.mean() * 100), 3) if len(win) else None,
                   "median_stop_pct": al["median_stop_pct"], "median_hold_min": int(tr.minutes.median()),
                   "net_pct": round(sum(nets), 1), "maxdd_pct": al["portfolio_max_drawdown_pct"], "pf": al["profit_factor"],
                   "fold_net_pct": nets, "fold_trades": nt, "score": round(float(np.median(sc)), 3), "R_by_exit": al["R_by_exit"],
                   "coins_positive": int(sum(v["pnl_pct"] > 0 for v in al["by_symbol"].values())),
                   "eligible": bool(min(nt) >= 20 and sum(n > 0 for n in nets) >= 4 and al["avg_R"] >= 0.05)}
    for k, r in rows.items():
        nb = [rows[kk]["avg_R"] for kk in rows if sum(x != y for x, y in zip(k, kk)) == 1]
        r["neighbor_median_avg_R"] = round(float(np.median(nb)), 4) if nb else None
    ranked = sorted(rows.values(), key=lambda r: -r["score"])
    sel = next((r for r in ranked if r["eligible"] and (r["neighbor_median_avg_R"] or -1) > 0), None)
    (OUT / "dev_grid.json").write_text(json.dumps(ranked, indent=1, ensure_ascii=False, default=str))
    print("eligible", sum(r["eligible"] for r in ranked), "/", len(ranked))
    print("tf entry stop exit | trades/day win avgR costR payoff win% stop% hold | net DD PF coins+ | folds | nbR score elig")
    for r in sorted(rows.values(), key=lambda r: -r["avg_R"])[:48]:
        print(r["tf"], r["entry"], r["stop"], r["exit"], "|", r["per_day"], r["win_rate"], r["avg_R"], r["avg_cost_R"], r["realized_payoff"],
              r["avg_win_pct"], r["median_stop_pct"], r["median_hold_min"], "|", r["net_pct"], r["maxdd_pct"], r["pf"], r["coins_positive"], "|",
              r["fold_net_pct"], "|", r["neighbor_median_avg_R"], r["score"], r["eligible"])
    for d in DIMS:
        print("avg R by", d, {v: round(float(np.mean([r["avg_R"] for r in ranked if r[d] == v])), 4) for v in dict.fromkeys(r[d] for r in ranked)})
    print("SELECTED", {d: sel[d] for d in DIMS} if sel else None)
    if a.freeze and sel:
        h5 = json.loads((E.ROOT.parent / "strategy_portfolio" / "holdout5" / "selected.json").read_text())
        code = ["ema_config.py", "ema_data.py", "ema2_data.py", "ema2_backtest.py", "ema4_backtest.py", "ema4_dev.py", "ema4_holdout.py"]
        (OUT / "frozen.json").write_text(json.dumps({"selected": {d: sel[d] for d in DIMS}, "dev_row": sel, "holdout_symbols": h5["selected"],
                                                     "holdout_sha256": h5["sha256"], "code_sha256": {f: sha(E.ROOT / f) for f in code}},
                                                    indent=2, ensure_ascii=False, default=str))
        print("frozen")


if __name__ == "__main__":
    main()
