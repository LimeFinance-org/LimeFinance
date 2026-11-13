"""第 1 项：在从未使用过的数据（2022–2024，原 12 币以外、2021 年底前已上线的 100 个币，含之后下架的币）上，
一次性检验当前最好的组合：插针方案 C 多空都做 + 方向分开熔断（3 笔 / 240 分钟）+ 单日亏损上限（当日已平仓合计 ≤ −3R 则当天不再开新单），
每笔风险 0.5%。参数全部沿用，不做调整。

主结论（预登记门槛，全部满足才算通过）见 GATES；组成部分的取舍规则见 KEEP_RULES。
python t22_run.py --freeze  先冻结（代码、数据摘要）；已有报告时拒绝重跑（--rerun 仅复现）。
"""
from __future__ import annotations

import argparse
import hashlib
import json

import numpy as np
import pandas as pd

import ls_core as L
import mk_data as M
from pf_sim import simulate

ROOT = L.ROOT
D = ROOT / "t22"
START, END = "2022-01-08", "2024-12-31 23:59"
V = (0.050, 0.8, 1.0, 120)
DAILY_STOP_R = 3.0
GATES = ["交易数 ≥ 300", "每笔平均 R ≥ 0.05", "总盈利 ÷ 总亏损 ≥ 1.15", "每笔风险 0.5% 复利：年化 > 0 且最大回撤 ≤ 25%",
         "6 个半年中 ≥ 4 个总 R 为正", "成交需穿过 0.1% 时每笔平均净收益 > 0"]
KEEP_RULES = {"空单": "空单每笔 R ≥ 0.03，且（熔断 + 单日止损下）多空组合的 年化÷回撤 ≥ 只做多",
              "单日止损": "多空组合加单日止损后 年化÷回撤 ≥ 不加"}
CODE = ["pf_sim.py", "opt_dev.py", "mk_data.py", "tp3_dev.py", "ls_core.py", "t22_run.py"]


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def daily_stop(t, lim_r=DAILY_STOP_R):
    """当日（UTC）已平仓（平仓时间 ≤ 本笔开仓时间）的 R 合计 ≤ −lim_r 时，当天不再开新单。"""
    if not len(t):
        return t
    t = t.sort_values("entry_time"); keep = []
    for _, g in t.groupby(t.entry_time.dt.date):
        taken = []
        for r in g.itertuples():
            if sum(c.R for c in taken if c.exit_time <= r.entry_time) <= -lim_r:
                continue
            keep.append(r.Index); taken.append(r)
    return t.loc[keep]


def stats(t):
    if not len(t):
        return {"trades": 0, "avg_R": 0.0, "sum_R": 0.0}
    t = t.sort_values("exit_time"); R = t.R.to_numpy(); eq = np.concatenate([[0], np.cumsum(R)])
    pos, neg = t.net[t.net > 0].sum(), -t.net[t.net < 0].sum()
    half = t.groupby(t.entry_time.dt.year.astype(str) + np.where(t.entry_time.dt.month <= 6, "H1", "H2")).R.sum()
    tp = t[t.reason == "tp"]
    return {"trades": int(len(t)), "per_day": round(len(t) / 1089, 2), "win_rate": round(float((t.net > 0).mean()), 3),
            "avg_net_pct": round(float(t.net.mean() * 100), 3), "avg_R": round(float(R.mean()), 4), "sum_R": round(float(R.sum()), 1),
            "maxdd_R": round(float(np.max(np.maximum.accumulate(eq) - eq)), 1), "profit_factor": round(float(pos / neg), 3) if neg > 0 else None,
            "min_tp_net_pct": round(float(tp.net.min() * 100), 2) if len(tp) else None, "worst_trade_pct": round(float(t.net.min() * 100), 1),
            "half_year_sum_R": {k: round(float(v), 1) for k, v in half.items()}, "positive_half_years": int((half > 0).sum())}


def port(t):
    s = simulate(t, {"WICK": 0.005}, START, END) if len(t) else {}
    s["ret_over_dd"] = round(s["cagr_pct"] / s["max_dd_pct"], 3) if s.get("max_dd_pct") else None
    return s


def fills(syms, through=None):
    parts = []
    for s in syms:
        df, fund = M._prep(s, D / "data" / f"{s}_1m.parquet", D / "data" / f"{s}_funding.csv")
        tr = L.run_ls(df, fund, *V, START, END, through=through)
        if len(tr):
            parts.append(tr)
    return pd.concat(parts, ignore_index=True)


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--freeze", action="store_true"); ap.add_argument("--rerun", action="store_true")
    a = ap.parse_args()
    sel = json.loads((D / "selected.json").read_text())
    if a.freeze:
        (D / "frozen.json").write_text(json.dumps({"variant": V, "daily_stop_R": DAILY_STOP_R, "breaker": [L.BRK_K, L.BRK_W], "period": [START, END],
                                                   "gates": GATES, "keep_rules": KEEP_RULES, "symbols": sel["selected"], "data_sha256": sel["sha256"],
                                                   "code_sha256": {c: sha(ROOT / c) for c in CODE}}, indent=2, ensure_ascii=False))
        print("frozen"); return
    out = D / "report.json"
    if out.exists() and not a.rerun:
        raise SystemExit("已运行过；复现加 --rerun。")
    fr = json.loads((D / "frozen.json").read_text())
    if {c: sha(ROOT / c) for c in CODE} != fr["code_sha256"]:
        raise SystemExit("代码与冻结摘要不一致")
    if {s: sha(D / "data" / f"{s}_1m.parquet") for s in fr["symbols"]} != fr["data_sha256"]:
        raise SystemExit("数据与冻结摘要不一致")
    raw = fills(fr["symbols"]); strict = fills(fr["symbols"], through=0.001)
    b, bs = L.apply_breaker(raw), L.apply_breaker(strict)
    long_b = b[b.side == 1]
    combos = {"只做多 + 熔断": long_b, "只做多 + 熔断 + 单日止损": daily_stop(long_b),
              "多空 + 熔断": b, "多空 + 熔断 + 单日止损（主方案）": daily_stop(b)}
    main_t = combos["多空 + 熔断 + 单日止损（主方案）"]; main_s = daily_stop(bs)
    sm, sx = stats(main_t), stats(main_s); pm = port(main_t)
    P = {k: port(v) for k, v in combos.items()}
    g = [sm["trades"] >= 300, sm["avg_R"] >= 0.05, (sm["profit_factor"] or 0) >= 1.15,
         pm.get("cagr_pct", -1) > 0 and pm.get("max_dd_pct", 999) <= 25, sm["positive_half_years"] >= 4, sx["avg_net_pct"] > 0]
    short_s = stats(daily_stop(b)[lambda x: x.side == -1])
    keep = {"空单": bool(short_s["avg_R"] >= 0.03 and (P["多空 + 熔断 + 单日止损（主方案）"]["ret_over_dd"] or -9) >= (P["只做多 + 熔断 + 单日止损"]["ret_over_dd"] or -9)),
            "单日止损": bool((P["多空 + 熔断 + 单日止损（主方案）"]["ret_over_dd"] or -9) >= (P["多空 + 熔断"]["ret_over_dd"] or -9))}
    ended = set(sel.get("ended_early", {}))
    by_coin = main_t.groupby("symbol").R.sum()
    rep = {"symbols": len(fr["symbols"]), "ended_early": sorted(ended), "main": sm, "main_strict_fill": sx, "main_portfolio_0.5pct": pm,
           "long_side": stats(main_t[main_t.side == 1]), "short_side": short_s,
           "combos": {k: {"stats": stats(v), "portfolio_0.5pct": P[k]} for k, v in combos.items()},
           "coins_positive": f"{int((by_coin > 0).sum())}/{by_coin.size}",
           "delisted_coins_sum_R": round(float(by_coin[by_coin.index.isin(ended)].sum()), 1),
           "delisted_coins_detail_R": by_coin[by_coin.index.isin(ended)].round(1).to_dict(),
           "by_year": {int(y): stats(x) for y, x in main_t.groupby(main_t.entry_time.dt.year)},
           "gates": dict(zip(fr["gates"], map(bool, g))), "passed": bool(all(g)), "keep": keep, "keep_rules": fr["keep_rules"]}
    out.write_text(json.dumps(rep, indent=2, ensure_ascii=False, default=str))
    main_t.to_parquet(D / "trades_main.parquet", index=False)
    Lr = ["# 第 1 项一次性检验：2022–2024，100 个从未使用过的币（含之后下架的币）", "",
          f"方案：插针方案 C（深度 ≥5%、止盈 0.8×、止损 1.0×、120 分钟）多空都做 + 方向分开熔断 + 单日亏 {DAILY_STOP_R:.0f}R 停；每笔风险 0.5%。", "",
          "## 预登记门槛（主方案）", "", "| 门槛 | 结果 |", "|---|---|"] + [f"| {k} | {'通过' if v else '未通过'} |" for k, v in rep["gates"].items()]
    Lr += ["", f"**结论：{'全部通过' if rep['passed'] else '未通过'}**", "", "## 组成部分", "",
           "| 组合 | 交易 | 每天 | 胜率 | 每笔净 % | 每笔 R | 总 R | 年化 % | 最大回撤 % | 年化÷回撤 |", "|---|---|---|---|---|---|---|---|---|---|"]
    for k, v in rep["combos"].items():
        s, p_ = v["stats"], v["portfolio_0.5pct"]
        Lr.append(f"| {k} | {s['trades']} | {s.get('per_day')} | {s.get('win_rate')} | {s.get('avg_net_pct')} | {s['avg_R']} | {s['sum_R']} | "
                  f"{p_.get('cagr_pct')} | {p_.get('max_dd_pct')} | {p_.get('ret_over_dd')} |")
    Lr += ["", f"取舍（预登记）：空单 → {'保留' if keep['空单'] else '不保留'}；单日止损 → {'保留' if keep['单日止损'] else '不保留'}", "",
           f"多单：{rep['long_side']['trades']} 笔、每笔 {rep['long_side']['avg_R']}R；空单：{short_s['trades']} 笔、每笔 {short_s['avg_R']}R", "",
           f"成交需穿过 0.1%：每笔净 {sx['avg_net_pct']}%、{sx['avg_R']}R", "", f"盈利币种：{rep['coins_positive']}", "",
           f"中途下架的币（{len(ended)} 个）合计 {rep['delisted_coins_sum_R']}R：{rep['delisted_coins_detail_R']}", "",
           "按年：" + "；".join(f"{y}：{s['trades']} 笔、{s['avg_R']}R、总 {s['sum_R']}R" for y, s in rep["by_year"].items()), "",
           f"半年总 R：{sm['half_year_sum_R']}", ""]
    (D / "REPORT.md").write_text("\n".join(Lr))
    print("\n".join(Lr))


if __name__ == "__main__":
    main()
