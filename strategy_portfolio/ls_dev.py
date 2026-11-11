"""多空双向在已用过的数据上的表现（dev）。预先登记的规则：
- 候选：C（深度下限 5%、止盈 0.8）、A（下限 3.9%、止盈 0.8），止损 1.0、最长 120 分钟；
- 空单保留条件：dev 上（熔断后）空单每笔平均 R ≥ 0.05 且总盈利 ÷ 总亏损 ≥ 1.1；否则只做多；
- 在保留空单的前提下，A、C 中取 2025–26 每天信号数更多、且每笔平均 R ≥ 0.05 的；都不满足取 C。
dev：原 12 币 2020-01 → 2026-10；其余 194 个币 2025-01 → 2026-10。输出 ls/dev_summary.json；--freeze 写 ls/frozen.json
"""
import argparse
import hashlib
import json

import pandas as pd

import ls_core as L

V = {"C": (0.050, 0.8, 1.0, 120), "A": (0.039, 0.8, 1.0, 120)}


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--freeze", action="store_true"); a = ap.parse_args()
    (L.ROOT / "ls").mkdir(exist_ok=True)
    cache = L.ROOT / "data" / "ls_dev_fills.parquet"
    if cache.exists():
        allt = pd.read_parquet(cache)
    else:
        parts = []
        for sym, uni, start in L.dev_sets():
            df, fund = L.load_any(sym, uni)
            end = "2021-12-31 23:59" if uni == "time2021" else "2026-10-31 23:59"
            for k, v in V.items():
                tr = L.run_ls(df, fund, *v, start, end)
                if len(tr):
                    parts.append(tr.assign(variant=k, universe=uni))
            print(sym, uni, flush=True)
        allt = pd.concat(parts, ignore_index=True); allt.to_parquet(cache, index=False)
    out = {}
    for k in V:
        t = allt[allt.variant == k]
        b = pd.concat([L.apply_breaker(t[t.universe == "time2021"]), L.apply_breaker(t[t.universe != "time2021"])])
        rec = b[b.entry_time >= "2025-01-01"]
        out[k] = {"all_periods": {"long": L.stats(b[b.side == 1]), "short": L.stats(b[b.side == -1]), "both": L.stats(b)},
                  "2025_2026_206coins": {"long": L.stats(rec[rec.side == 1], L.DAYS_2025_2026), "short": L.stats(rec[rec.side == -1], L.DAYS_2025_2026),
                                         "both": L.stats(rec, L.DAYS_2025_2026)},
                  "short_by_period_avg_R": {p: round(float(x.R.mean()), 3) for p, x in b[b.side == -1].groupby(
                      pd.cut(b[b.side == -1].entry_time, pd.to_datetime(["2019-01-01", "2022-01-01", "2025-01-01", "2027-01-01"]), labels=["2020-21", "2022-24", "2025-26"]),
                      observed=True)}}
        o = out[k]
        print(k, V[k])
        for side in ("long", "short", "both"):
            x = o["2025_2026_206coins"][side]
            print(f"  2025-26 {side:5s}: {x['trades']} 笔, 每天 {x.get('per_day')}, ≥10 的天 {x.get('share_days_ge10')}, 胜率 {x.get('win_rate')}, "
                  f"每笔 {x.get('avg_net_pct')}%, R {x['avg_R']}, PF {x.get('profit_factor')}, 止盈最小 {x.get('min_tp_net_pct')}%")
        sa = o["all_periods"]["short"]
        print(f"  空单全期: {sa['trades']} 笔, R {sa['avg_R']}, PF {sa.get('profit_factor')}, 分期 {o['short_by_period_avg_R']}")
    keep_short = {k: out[k]["all_periods"]["short"]["avg_R"] >= 0.05 and (out[k]["all_periods"]["short"].get("profit_factor") or 0) >= 1.1 for k in V}
    cand = [k for k in V if keep_short[k] and out[k]["all_periods"]["both"]["avg_R"] >= 0.05]
    sel = max(cand, key=lambda k: out[k]["2025_2026_206coins"]["both"]["per_day"]) if cand else "C"
    sides = "both" if sel in cand else "long"
    res = {"variants": {k: list(v) for k, v in V.items()}, "results": out, "keep_short": keep_short, "selected": sel, "sides": sides}
    (L.ROOT / "ls" / "dev_summary.json").write_text(json.dumps(res, indent=1, ensure_ascii=False, default=str))
    print("keep_short", keep_short, "| SELECTED", sel, sides)
    if a.freeze:
        h5 = json.loads((L.ROOT / "holdout5" / "selected.json").read_text())
        code = ["pf_sim.py", "opt_dev.py", "mk_data.py", "tp3_dev.py", "ls_core.py", "ls_dev.py", "ls_holdout.py"]
        sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()  # noqa: E731
        (L.ROOT / "ls" / "frozen.json").write_text(json.dumps({"selected": sel, "sides": sides, "variant": list(V[sel]),
                                                               "holdout5_symbols": h5["selected"], "holdout5_sha256": h5["sha256"],
                                                               "code_sha256": {c: sha(L.ROOT / c) for c in code}}, indent=2, ensure_ascii=False))
        print("frozen")


if __name__ == "__main__":
    main()
