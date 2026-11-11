"""一次性检验：方案 C（深度下限 5%、止盈 0.8×、止损 1.0×、120 分钟），在第五批从未用过的币（排名 181 名起，数据完整）上，2025-01 → 2026-10。
主结论只看 dev 选定的方向（ls/frozen.json 的 sides）；另一方向（空单）作为参考单独报告，不参与判定。
同时报告“全部币合并”（dev 206 个 + 本批）每天的信号数（描述性）。已有报告时拒绝重跑（--rerun 仅复现）。"""
from __future__ import annotations

import argparse
import hashlib
import json

import pandas as pd

import ls_core as L
from pf_sim import simulate

START, END = "2025-01-01", "2026-10-31 23:59"
GATES = ["交易数 ≥ 150", "止盈成交的单每笔净收益都 > 3%", "每笔平均 R ≥ 0.05", "总盈利 ÷ 总亏损 ≥ 1.2",
         "成交需穿过 0.1% 时每笔平均净收益 > 0", "每笔风险 0.5% 复利：年化 > 0 且最大回撤 ≤ 20%"]


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--rerun", action="store_true"); a = ap.parse_args()
    out = L.ROOT / "ls" / "holdout_report.json"
    if out.exists() and not a.rerun:
        raise SystemExit("已运行过；复现加 --rerun。")
    fr = json.loads((L.ROOT / "ls" / "frozen.json").read_text())
    if {c: sha(L.ROOT / c) for c in fr["code_sha256"]} != fr["code_sha256"]:
        raise SystemExit("代码与冻结摘要不一致")
    if {s: sha(L.ROOT / "holdout5" / "data" / f"{s}_1m.parquet") for s in fr["holdout5_symbols"]} != fr["holdout5_sha256"]:
        raise SystemExit("检验数据与冻结摘要不一致")
    v = fr["variant"]; main_side = 1 if fr["sides"] == "long" else 0
    raw, strict = [], []
    for s in fr["holdout5_symbols"]:
        df, fund = L.load_any(s, "holdout5")
        raw.append(L.run_ls(df, fund, *v, START, END)); strict.append(L.run_ls(df, fund, *v, START, END, through=0.001))
    raw = pd.concat([x for x in raw if len(x)], ignore_index=True); strict = pd.concat([x for x in strict if len(x)], ignore_index=True)
    b, bs = L.apply_breaker(raw), L.apply_breaker(strict)
    pick = (lambda t: t[t.side == 1]) if main_side == 1 else (lambda t: t)
    m, ms = pick(b), pick(bs)
    n_coins = len(fr["holdout5_symbols"]); D = L.DAYS_2025_2026
    sm, sx = L.stats(m, D), L.stats(ms, D)
    pf = {f"{r:.2%}": simulate(m, {"WICK": r}, START, END) for r in (0.0025, 0.005, 0.01)}
    g = [sm["trades"] >= 150, (sm["min_tp_net_pct"] or 0) > 3, sm["avg_R"] >= 0.05, (sm["profit_factor"] or 0) >= 1.2,
         sx["avg_net_pct"] > 0, pf["0.50%"].get("cagr_pct", -1) > 0 and pf["0.50%"].get("max_dd_pct", 999) <= 20]
    # 全部币合并（描述性）：dev 206 个币 + 本批，熔断一起执行
    dev = pd.read_parquet(L.ROOT / "data" / "ls_dev_fills.parquet")
    dev = dev[(dev.variant == fr["selected"]) & (dev.universe != "time2021") & (dev.entry_time >= START)].drop(columns=["variant", "universe"])
    pooled = L.apply_breaker(pd.concat([dev, raw], ignore_index=True))
    n_all = dev.symbol.nunique() + n_coins
    rep = {"selected": fr["selected"], "sides": fr["sides"], "variant": v, "n_coins": n_coins,
           "main": sm, "main_strict_fill": sx, "main_by_coin_positive": f"{int((m.groupby('symbol').R.sum() > 0).sum())}/{m.symbol.nunique()}",
           "portfolio_main": pf, "short_reference": L.stats(b[b.side == -1], D), "both_reference": L.stats(b, D),
           "portfolio_both_reference_0.5pct": simulate(b, {"WICK": 0.005}, START, END),
           "pooled_all_coins": {"n_coins": n_all, "long": L.stats(pooled[pooled.side == 1], D), "short": L.stats(pooled[pooled.side == -1], D),
                                "both": L.stats(pooled, D),
                                "portfolio_long_0.5pct": simulate(pooled[pooled.side == 1], {"WICK": 0.005}, START, END),
                                "portfolio_both_0.5pct": simulate(pooled, {"WICK": 0.005}, START, END)},
           "by_quarter_sum_R_main": {str(k): round(float(x), 1) for k, x in m.groupby(m.exit_time.dt.to_period("Q")).R.sum().items()},
           "gates": dict(zip(GATES, map(bool, g))), "passed": bool(all(g))}
    out.write_text(json.dumps(rep, indent=2, ensure_ascii=False, default=str))
    b.to_parquet(L.ROOT / "ls" / "holdout_trades.parquet", index=False)
    fl, r, s_, H = v
    Lh = ["# 一次性检验：扩大币种 + 空单参考（方案 C，止盈 ≥ 3%）", "",
          f"- 方案 C：深度 = max(24σ, {fl:.0%})，止盈 {r}×深度，止损 {s_}×深度，最长 {H} 分钟；熔断按方向分开（240 分钟内 ≥3 笔同方向则停）",
          f"- 主结论方向：{'只做多（dev 上空单未达 0.05R，按预登记规则不采用）' if main_side == 1 else '多空都做'}",
          f"- {n_coins} 个从未用过的币（成交额排名第 181 名起、数据完整），{START} → 2026-10-31", "", "## 预登记门槛（主方向）", "", "| 门槛 | 结果 |", "|---|---|"]
    Lh += [f"| {k} | {'通过' if x else '未通过'} |" for k, x in rep["gates"].items()]
    Lh += ["", f"**结论：{'全部通过' if rep['passed'] else '未通过'}**", "",
           "| 本批币 | 交易数 | 每天 | 胜率 | 盈利单平均 % | 亏损单平均 % | 每笔净 % | 止盈最小净 % | 每笔 R | 总 R | 盈亏总比 |", "|---|---|---|---|---|---|---|---|---|---|---|"]
    for n, x in (("主方向", sm), ("主方向 + 成交需穿过 0.1%", sx), ("空单（参考）", rep["short_reference"]), ("多空合计（参考）", rep["both_reference"])):
        Lh.append(f"| {n} | {x['trades']} | {x.get('per_day')} | {x.get('win_rate')} | {x.get('avg_win_pct')} | {x.get('avg_loss_pct')} | {x.get('avg_net_pct')} | "
                  f"{x.get('min_tp_net_pct')} | {x['avg_R']} | {x['sum_R']} | {x.get('profit_factor')} |")
    Lh += ["", f"盈利币种（主方向）：{rep['main_by_coin_positive']}", "", "| 组合（复利） | 年化 % | 最大回撤 % | 最差月 % |", "|---|---|---|---|"]
    for k, p_ in pf.items():
        Lh.append(f"| 主方向，每笔风险 {k} | {p_.get('cagr_pct')} | {p_.get('max_dd_pct')} | {p_.get('worst_month_pct')} |")
    p_ = rep["portfolio_both_reference_0.5pct"]
    Lh.append(f"| 多空合计（参考），每笔风险 0.50% | {p_.get('cagr_pct')} | {p_.get('max_dd_pct')} | {p_.get('worst_month_pct')} |")
    P_ = rep["pooled_all_coins"]
    Lh += ["", f"## 全部 {n_all} 个币合并（描述性，含已用过的币）", "", "| | 交易数 | 每天信号 | 有信号的天 | ≥10 个的天 | 每笔净 % | 每笔 R |", "|---|---|---|---|---|---|---|"]
    for n in ("long", "short", "both"):
        x = P_[n]
        Lh.append(f"| {dict(long='只做多', short='只做空', both='多空都做')[n]} | {x['trades']} | {x.get('per_day')} | {x.get('share_days_with_trade')} | "
                  f"{x.get('share_days_ge10')} | {x.get('avg_net_pct')} | {x['avg_R']} |")
    Lh += ["", f"组合（每笔风险 0.5%）：只做多 年化 {P_['portfolio_long_0.5pct'].get('cagr_pct')}% / 回撤 {P_['portfolio_long_0.5pct'].get('max_dd_pct')}%；"
           f"多空 年化 {P_['portfolio_both_0.5pct'].get('cagr_pct')}% / 回撤 {P_['portfolio_both_0.5pct'].get('max_dd_pct')}%", "",
           f"分季度总 R（主方向）：{rep['by_quarter_sum_R_main']}", ""]
    (L.ROOT / "ls" / "HOLDOUT_REPORT.md").write_text("\n".join(Lh))
    print("\n".join(Lh))


if __name__ == "__main__":
    main()
