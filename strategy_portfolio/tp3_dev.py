"""“每笔止盈 ≥ 3%”方案：在已用过的数据上比较 4 个预先写死的候选，选出一个后冻结（--freeze）。

做法：挂单深度 = max(24σ, FLOOR)×价格（给深度加下限），止盈 = r×针深，止损 = 1.0×针深；只做多；熔断 3 个币 / 240 分钟。
候选（最小止盈都 ≥ 3.1%，扣 0.04% 往返 maker 手续费后净赚 > 3%）：
  A: FLOOR 3.9%, r 0.8, H 120    B: FLOOR 3.1%, r 1.0, H 120    C: FLOOR 5.0%, r 0.8, H 120    D: FLOOR 3.9%, r 0.8, H 240
dev 数据（全部已看过）：原 12 币 2020-01 → 2026-10；其余 134 个币 2025-01 → 2026-10。
选择规则（预先登记）：交易数 ≥ 300 且每笔 R ≥ 0.05 的候选中取总 R 最高者；没有则判定 dev 未通过。
"""
from __future__ import annotations

import argparse
import hashlib
import json

import numpy as np
import pandas as pd

import mk_data as M
import opt_dev as O
from pf_sim import breaker, simulate

ROOT = M.P.ROOT
K_SIGMA = 24.0
VARIANTS = {"base": (0.0, 0.8, 1.0, 120), "A": (0.039, 0.8, 1.0, 120), "B": (0.031, 1.0, 1.0, 120),
            "C": (0.050, 0.8, 1.0, 120), "D": (0.039, 0.8, 1.0, 240)}
END = "2026-10-31 23:59"


def run_variant(df, fund, v, start, end, through=None):
    floor, r, s, H = v
    orig = df["sigma_pct"].to_numpy()
    df["sigma_pct"] = np.maximum(orig, floor / K_SIGMA)          # 深度 = 24 × max(σ, FLOOR/24) = max(24σ, FLOOR)
    try:
        tr = O.run_cfg(df, fund, K_SIGMA, r, s, H, "none", start, end, through=through)
    finally:
        df["sigma_pct"] = orig
    if len(tr):
        tr["tp_pct"] = r * tr.stop_pct / s
    return tr


def dev_sets():
    u = [(s, "orig12", "2022-03-13") for s in M.P.ORIG] + [(s, "time2021", "2020-01-01") for s in M.P.ORIG]
    u += [(s, "new14", "2025-01-01") for s in M.P.NEW]
    for d, uni in (("newbatch", "nb24"), ("holdout2", "holdout2"), ("holdout3", "holdout3")):
        u += [(s, uni, "2025-01-01") for s in json.loads((ROOT / d / "selected.json").read_text())["selected"]]
    return u


def load(sym, uni):
    if uni in ("holdout3", "time2021"):
        return M.load_holdout(sym, uni)
    if uni == "holdout4":
        d = ROOT / "holdout4" / "data"
        return M._prep(sym, d / f"{sym}_1m.parquet", d / f"{sym}_funding.csv")
    return O.load(sym, uni)


def stats(t):
    if not len(t):
        return {"trades": 0, "sum_R": 0.0, "avg_R": 0.0}
    t = t.sort_values("exit_time"); R = t.R.to_numpy(); eq = np.concatenate([[0], np.cumsum(R)])
    win = t[t.net > 0]; tp = t[t.reason == "tp"]
    pos, neg = t.net[t.net > 0].sum(), -t.net[t.net < 0].sum()
    half = t.groupby(t.entry_time.dt.year.astype(str) + np.where(t.entry_time.dt.month <= 6, "H1", "H2")).R.sum()
    return {"trades": int(len(t)), "win_rate": round(float((t.net > 0).mean()), 3), "tp_rate": round(float(len(tp) / len(t)), 3),
            "avg_net_pct": round(float(t.net.mean() * 100), 3), "avg_win_pct": round(float(win.net.mean() * 100), 2) if len(win) else None,
            "avg_loss_pct": round(float(t.net[t.net <= 0].mean() * 100), 2) if (t.net <= 0).any() else None,
            "min_tp_net_pct": round(float(tp.net.min() * 100), 2) if len(tp) else None,
            "share_of_wins_above_3pct": round(float((win.net > 0.03).mean()), 3) if len(win) else None,
            "avg_R": round(float(R.mean()), 4), "sum_R": round(float(R.sum()), 1),
            "maxdd_R": round(float(np.max(np.maximum.accumulate(eq) - eq)), 1),
            "profit_factor": round(float(pos / neg), 3) if neg > 0 else None, "worst_trade_pct": round(float(t.net.min() * 100), 1),
            "positive_half_years": f"{int((half > 0).sum())}/{len(half)}", "exit_reasons": t.reason.value_counts().to_dict()}


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--freeze", action="store_true"); a = ap.parse_args()
    cache = ROOT / "data" / "tp3_dev_fills.parquet"
    if cache.exists():
        allt = pd.read_parquet(cache)
    else:
        parts = []
        for sym, uni, start in dev_sets():
            df, fund = load(sym, uni)
            end = "2021-12-31 23:59" if uni == "time2021" else END
            for name, v in VARIANTS.items():
                tr = run_variant(df, fund, v, start, end)
                if len(tr):
                    parts.append(tr.assign(variant=name, universe=uni))
            print(sym, uni, flush=True)
        allt = pd.concat(parts, ignore_index=True); allt.to_parquet(cache, index=False)
    out = {}
    for name in VARIANTS:
        t = allt[allt.variant == name]
        b = pd.concat([breaker(t[t.universe == "time2021"], 3, 240), breaker(t[t.universe != "time2021"], 3, 240)])
        s = stats(b)
        s["portfolio_2025_2026_risk_0.5pct"] = {k: v for k, v in simulate(b[b.universe != "time2021"], {"WICK": 0.005}, "2025-01-01", END).items()
                                                if k in ("cagr_pct", "max_dd_pct", "worst_month_pct")}
        s["by_period_avg_net_pct"] = {p: round(float(x.net.mean() * 100), 2) for p, x in b.groupby(
            np.where(b.entry_time < "2022-01-01", "2020-21", np.where(b.entry_time < "2025-01-01", "2022-24", "2025-26")))}
        s["eligible"] = bool(name != "base" and s["trades"] >= 300 and s["avg_R"] >= 0.05)
        out[name] = s
        print(name, VARIANTS[name], {k: s[k] for k in ("trades", "win_rate", "tp_rate", "avg_net_pct", "avg_win_pct", "avg_loss_pct", "min_tp_net_pct",
                                                      "share_of_wins_above_3pct", "avg_R", "sum_R", "maxdd_R", "worst_trade_pct",
                                                      "positive_half_years", "eligible")})
        print("   ", s["by_period_avg_net_pct"], s["portfolio_2025_2026_risk_0.5pct"], s["exit_reasons"])
    el = [n for n in out if out[n]["eligible"]]
    sel = max(el, key=lambda n: out[n]["sum_R"]) if el else None
    (ROOT / "tp3" / "dev_summary.json").write_text(json.dumps({"variants": {k: list(v) for k, v in VARIANTS.items()}, "results": out, "selected": sel},
                                                              indent=1, ensure_ascii=False, default=str))
    print("SELECTED", sel)
    if a.freeze and sel:
        h4 = json.loads((ROOT / "holdout4" / "selected.json").read_text())
        code = ["pf_sim.py", "opt_dev.py", "mk_data.py", "tp3_dev.py", "tp3_holdout.py"]
        (ROOT / "tp3" / "frozen.json").write_text(json.dumps({"selected": sel, "variant": list(VARIANTS[sel]), "dev_row": out[sel], "dev_base_row": out["base"],
                                                              "holdout4_symbols": h4["selected"], "holdout4_sha256": h4["sha256"],
                                                              "code_sha256": {c: sha(ROOT / c) for c in code}}, indent=2, ensure_ascii=False, default=str))
        print("frozen")


if __name__ == "__main__":
    main()
