"""挂单接下插针：冻结后只运行一次的样本外评估（2025-01 → 2026-10）。

python wick_oos_limit.py --freeze   # 写 artifacts/limit_frozen.json（配置、门槛、代码与数据摘要），运行 OOS 前提交
python wick_oos_limit.py            # 校验摘要后运行一次 OOS；已有报告时拒绝重跑（--rerun 仅复现）
"""
from __future__ import annotations

import argparse
import hashlib
import json

import numpy as np
import pandas as pd

import wick_config as W
import wick_data as D
from wick_backtest import run_limit, summarize

PRIMARY = {"side": "long", "k": 24.0, "tp_frac": 0.8, "stop_frac": 1.0, "max_hold": 120}
SECONDARY_K = [16.0, 20.0, 28.0, 32.0, 40.0, 48.0]
CODE = ["wick_config.py", "wick_data.py", "wick_backtest.py", "wick_oos_limit.py"]
GATES = ["组合净收益 > 0", "Profit Factor ≥ 1.2", "最大回撤 ≤ 10%", "交易数 ≥ 150", "加重成本后净收益 > 0",
         "≥ 7/12 币种净收益为正", "针深关系重现：每笔净收益 40σ ≥ 24σ ≥ 16σ"]


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def hashes():
    syms = [s for s in W.SYMBOLS if (W.DATA_DIR / f"bars_{s}.parquet").exists()]
    return {"code": {c: sha(W.ROOT / c) for c in CODE}, "bars": {s: sha(W.DATA_DIR / f"bars_{s}.parquet") for s in syms}}


def stats(tr, n):
    if len(tr) == 0:
        return {"trades": 0}
    s = summarize(tr, n, W.TEST_START, W.TEST_END, full=True)
    stopped = tr.reason.isin(["stop", "stop_gap", "stop_fillbar"]).to_numpy(); tp = (tr.reason == "tp").to_numpy()
    pess = tr.net - tp * (W.TAKER_FEE - W.MAKER_FEE) - stopped * 0.001
    daily = tr.set_index("entry_time").net.resample("1D").sum(); daily = daily[daily != 0]
    s["pessimistic_avg_net_pct"] = round(float(pess.mean() * 100), 4)
    s["pessimistic_portfolio_net_pct"] = round(float(pess.sum() / n * 100), 2)
    s["t_by_day"] = round(float(daily.mean() / daily.std(ddof=1) * np.sqrt(len(daily))), 2) if len(daily) > 2 else None
    s["symbols_positive"] = int(sum(v["sum_net_pct"] > 0 for v in s["by_symbol"].values()))
    return s


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--freeze", action="store_true"); ap.add_argument("--rerun", action="store_true")
    a = ap.parse_args()
    fz = W.ARTIFACT_DIR / "limit_frozen.json"
    if a.freeze:
        dev = json.loads((W.ARTIFACT_DIR / "limit_long_only_dev.json").read_text())
        fz.write_text(json.dumps({
            "primary": PRIMARY, "secondary_k": SECONDARY_K, "gates": GATES,
            "selection": "只做多、止盈 0.8×针深、止损 1.0×针深、最长 120 分钟；在 dev 交易数 ≥500 的针深中取相邻针深（含自身）"
                         "按天 t 值平均最高者 → k=24",
            "deviation_note": "原规则网格（多空都做、每折≥50 笔、6 折中≥5 折为正）没有合格配置；只做多和主配置是在看过 dev 诊断后确定的。"
                              "2025-01→2026-10 在本研究线从未被查看。",
            "dev_reference": {k: dev[k] for k in dev if k.endswith("_r0.8_s1.0")},
            "costs": {"maker": W.MAKER_FEE, "taker": W.TAKER_FEE, "stop_slippage": W.STOP_SLIPPAGE,
                      "mkt_slippage": W.MKT_SLIPPAGE, "trade_through": W.TRADE_THROUGH},
            "hashes": hashes()}, indent=2, ensure_ascii=False))
        print("frozen →", fz); return
    out = W.ARTIFACT_DIR / "limit_oos_report.json"
    if out.exists() and not a.rerun:
        raise SystemExit("OOS 已运行过。复现加 --rerun；看过之后修改策略必须换新的未看过数据。")
    frozen = json.loads(fz.read_text())
    if frozen["hashes"] != hashes():
        raise SystemExit("代码或数据与冻结摘要不一致")
    syms = list(frozen["hashes"]["bars"]); n = len(syms)
    bars = {}
    for s in syms:
        b = pd.read_parquet(W.DATA_DIR / f"bars_{s}.parquet")
        bars[s] = b[b.time >= pd.Timestamp(W.TEST_START) - pd.Timedelta(days=1)].reset_index(drop=True)
    fund = {s: D.funding(s) for s in syms}
    P = frozen["primary"]

    def run(k, through=None):
        old = W.TRADE_THROUGH
        if through is not None:
            W.TRADE_THROUGH = through
        tr = pd.concat([run_limit(bars[s], k, P["tp_frac"], P["stop_frac"], P["max_hold"], W.TEST_START, W.TEST_END, fund[s])
                        for s in syms], ignore_index=True)
        W.TRADE_THROUGH = old
        return tr

    allk = {k: run(k) for k in sorted([P["k"]] + frozen["secondary_k"])}
    prim = allk[P["k"]]; long_ = prim[prim.side == 1]
    s = stats(long_, n)
    by_k = {str(int(k)): {q: stats(t[t.side == 1], n).get(q) for q in ("trades", "win_rate", "avg_net_pct", "pessimistic_avg_net_pct",
                                                                    "portfolio_net_return_pct", "t_by_day", "symbols_positive")}
            for k, t in allk.items()}
    avg = lambda k: by_k[str(int(k))]["avg_net_pct"] or -9  # noqa: E731
    gates = dict(zip(frozen["gates"], [
        s["portfolio_net_return_pct"] > 0, (s["profit_factor"] or 0) >= 1.2, s["portfolio_max_drawdown_pct"] <= 10,
        s["trades"] >= 150, s["pessimistic_portfolio_net_pct"] > 0, s["symbols_positive"] >= 7,
        avg(40) >= avg(24) >= avg(16)]))
    rep = {"run_at": pd.Timestamp.now("UTC").isoformat(), "primary": P, "symbols": syms, "strategy": s, "gates": {k: bool(v) for k, v in gates.items()},
           "passed": bool(all(gates.values())), "long_by_depth": by_k,
           "short_side_same_config": {q: stats(prim[prim.side == -1], n).get(q) for q in ("trades", "win_rate", "avg_net_pct", "portfolio_net_return_pct")},
           "trade_through_0.1pct": {q: stats((lambda t: t[t.side == 1])(run(P["k"], 0.001)), n).get(q)
                                    for q in ("trades", "win_rate", "avg_net_pct", "portfolio_net_return_pct")}}
    out.write_text(json.dumps(rep, indent=2, ensure_ascii=False, default=str))
    long_.to_parquet(W.ARTIFACT_DIR / "limit_oos_trades.parquet", index=False)
    L = ["# OOS 报告：挂限价单接下插针（只做多），冻结后一次性运行", "",
         f"- 区间 {W.TEST_START} → {W.TEST_END}，{n} 个币，1 分钟 K 线；每币 1/{n} 资金、1 倍名义、不复利",
         f"- 主配置：每分钟在 收盘价×(1 − {P['k']:g}σ) 挂买单（只对下一分钟有效）；止盈 {P['tp_frac']}×针深，止损 {P['stop_frac']}×针深，最长 {P['max_hold']} 分钟", "",
         "## 预登记门槛", "", "| 门槛 | 结果 |", "|---|---|"] + [f"| {k} | {'通过' if v else '未通过'} |" for k, v in rep["gates"].items()]
    L += ["", f"**结论：{'全部通过' if rep['passed'] else '未通过'}**", "", "## 主配置结果", "", "| 指标 | 数值 |", "|---|---|"]
    for q in ("trades", "trades_per_day", "win_rate", "avg_net_pct", "pessimistic_avg_net_pct", "avg_win_pct", "avg_loss_pct", "profit_factor",
              "portfolio_net_return_pct", "pessimistic_portfolio_net_pct", "portfolio_max_drawdown_pct", "t_by_day", "worst_trade_pct",
              "worst_day_portfolio_pct", "portfolio_net_excl_top10_pct", "max_consecutive_losses", "median_hold_minutes", "symbols_positive"):
        L.append(f"| {q} | {s.get(q)} |")
    L += ["", f"分币种：{s['by_symbol']}", "", f"分季度：{s['by_quarter_net_pct']}", "", f"平仓原因：{s['exit_reasons']}", "",
          "## 各针深（只做多，仅报告）", "", "| 针深 σ | 交易数 | 胜率 | 每笔净 % | 加重成本后 % | 组合净 % | 按天 t | 盈利币种 |", "|---|---|---|---|---|---|---|---|"]
    L += [f"| {k} | {v['trades']} | {v['win_rate']} | {v['avg_net_pct']} | {v['pessimistic_avg_net_pct']} | {v['portfolio_net_return_pct']} | {v['t_by_day']} | {v['symbols_positive']} |"
          for k, v in by_k.items()]
    L += ["", f"做空一侧（同配置，仅报告）：{rep['short_side_same_config']}", "", f"成交需多穿过 0.1%（仅报告）：{rep['trade_through_0.1pct']}", ""]
    (W.ARTIFACT_DIR / "LIMIT_OOS_REPORT.md").write_text("\n".join(L))
    print("\n".join(L))


if __name__ == "__main__":
    main()
