"""v3 滚动优化。

python ema3_walkforward.py --freeze   # 记录代码摘要（运行前提交）
python ema3_walkforward.py            # 运行（已有报告时拒绝重跑，--rerun 仅复现）

步骤
1. 对每个币、每个候选配置、每个半年区块独立回测（区块结束强制平仓），得到逐笔交易；
2. 对每个决策日 t：只取结束于 t 之前的区块，按选择规则选出配置（或空仓）；
3. 用选中配置在 t 开始的区块里的交易作为样本外结果；拼接全部区块。
"""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json

import numpy as np
import pandas as pd

import ema3_config as C
import ema2_data as D2
import ema_data as D
from ema2_backtest import run, summarize

DIMS = ["tf", "entry", "stop", "htf", "be", "sides"]
CODE = ["ema_config.py", "ema_data.py", "ema2_config.py", "ema2_data.py", "ema2_backtest.py", "ema3_config.py", "ema3_walkforward.py"]


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def block_ranges():
    s = C.BLOCK_STARTS
    out = []
    for i, a in enumerate(s):
        b = (pd.Timestamp(s[i + 1]) - pd.Timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M") if i + 1 < len(s) else C.LAST_END
        out.append((a, b))
    return out


def configs():
    for tf, en, st, hf, be, sd in itertools.product(C.TIMEFRAMES_V2, C.ENTRIES, C.STOPS_V2, C.HTF, C.BREAKEVEN, ["both", "long", "short"]):
        yield (tf, en, st, hf, be, sd)


def all_block_trades(syms, group, blocks):
    """返回 {(配置, 区块起点): 交易表}；每个区块独立回测、结束强制平仓。"""
    res = {}
    for sym in syms:
        m1 = D2.load_1m(sym, group); fund = D2.funding(sym, group)
        for tf, mins in C.TIMEFRAMES_V2.items():
            b = D.indicators(D.resample(m1, mins)); ent = D2.entries(b); hf = D2.daily_filter(m1, b)
            for en, st, h in itertools.product(C.ENTRIES, C.STOPS_V2, C.HTF):
                s0, lim = ent[en]; f = hf[h]
                base = np.where((f == 9) | (f == s0), s0, 0).astype(np.int8)
                ref = np.where(np.isnan(lim), b["close"].to_numpy(), lim)
                for sd in ("both", "long", "short"):
                    side = base if sd == "both" else np.where(base == (1 if sd == "long" else -1), base, 0).astype(np.int8)
                    dist, sabs = D2.stops(b, side, ref, st)
                    for be in C.BREAKEVEN:
                        for a, z in blocks:
                            tr = run(sym, m1, b, side, lim, dist, sabs, a, z, mins, be, fund)
                            if len(tr):
                                res.setdefault(((tf, en, st, h, be, sd), a), []).append(
                                    tr[["symbol", "side", "entry_time", "exit_time", "reason", "R", "pnl", "stop_pct", "cost", "minutes"]])
        print(group or "main", sym, "done", flush=True)
    return {k: pd.concat(v, ignore_index=True) for k, v in res.items()}


def window_blocks(blocks, t, months):
    """决策日 t 之前、且在窗口内的区块起点（区块必须在 t 之前完整结束）。"""
    starts = [a for a, z in blocks if pd.Timestamp(z) < pd.Timestamp(t)]
    if months is not None:
        lo = pd.Timestamp(t) - pd.DateOffset(months=months)
        starts = [a for a in starts if pd.Timestamp(a) >= lo]
    return starts


def select(bt, cands, starts):
    best, best_sc, best_row = None, -np.inf, None
    for cfg in cands:
        parts = [bt[(cfg, a)] for a in starts if (cfg, a) in bt]
        if not parts:
            continue
        tr = pd.concat(parts, ignore_index=True)
        if len(tr) < C.MIN_TRAIN_TRADES or tr.R.mean() <= 0:
            continue
        s = summarize(tr, starts[0], starts[-1])
        sc = s["portfolio_net_return_pct"] / max(s["portfolio_max_drawdown_pct"], 2.0)
        if sc > best_sc:
            best, best_sc, best_row = cfg, sc, s
    return best, (round(float(best_sc), 3) if best else None), best_row


def walk(bt, bt_new, blocks, months, side_set):
    cands = [c for c in configs() if c[5] in C.SIDE_SETS[side_set]]
    first = pd.Timestamp(C.TRADE_START) + pd.DateOffset(months=months or 12)
    periods, oos, oos_new = [], [], []
    for a, z in blocks:
        if pd.Timestamp(a) < first:
            continue
        starts = window_blocks(blocks, a, months)
        assert all(pd.Timestamp(dict(blocks)[s]) < pd.Timestamp(a) for s in starts)   # 不使用决策日之后的数据
        cfg, sc, row = select(bt, cands, starts)
        tr = bt.get((cfg, a), pd.DataFrame()) if cfg else pd.DataFrame()
        trn = bt_new.get((cfg, a), pd.DataFrame()) if cfg and bt_new else pd.DataFrame()
        periods.append({"period": a, "train_blocks": starts, "selected": dict(zip(DIMS, cfg)) if cfg else "空仓",
                        "train_score": sc, "train_avg_R": row["avg_R"] if row else None,
                        "trades": int(len(tr)), "avg_R": round(float(tr.R.mean()), 4) if len(tr) else None,
                        "net_pct": round(float(tr.pnl.sum() * 100), 2) if len(tr) else 0.0,
                        "new_coin_trades": int(len(trn)), "new_coin_net_pct": round(float(trn.pnl.sum() * 100), 2) if len(trn) else 0.0})
        if len(tr):
            oos.append(tr)
        if len(trn):
            oos_new.append(trn)
    return periods, (pd.concat(oos, ignore_index=True) if oos else pd.DataFrame()), \
        (pd.concat(oos_new, ignore_index=True) if oos_new else pd.DataFrame())


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--freeze", action="store_true"); ap.add_argument("--rerun", action="store_true")
    a = ap.parse_args()
    C.ARTIFACT_DIR_V3.mkdir(parents=True, exist_ok=True)
    fz = C.ARTIFACT_DIR_V3 / "frozen.json"
    if a.freeze:
        fz.write_text(json.dumps({"code_sha256": {f: sha(C.ROOT / f) for f in CODE}, "windows": C.WINDOWS,
                                  "primary": [C.PRIMARY_WINDOW, C.PRIMARY_SIDES], "gates": C.WF_GATES,
                                  "min_train_trades": C.MIN_TRAIN_TRADES, "blocks": block_ranges()}, indent=2, ensure_ascii=False))
        print("frozen"); return
    out = C.ARTIFACT_DIR_V3 / "walkforward_report.json"
    if out.exists() and not a.rerun:
        raise SystemExit("已运行过；复现加 --rerun。")
    fr = json.loads(fz.read_text())
    bad = [f for f, h in fr["code_sha256"].items() if sha(C.ROOT / f) != h]
    if bad:
        raise SystemExit(f"代码与冻结摘要不一致：{bad}")
    blocks = block_ranges()
    bt = all_block_trades(C.SYMBOLS, None, blocks)
    man = json.loads((C.DATA_DIR / "holdout_manifest.json").read_text())
    new_syms = sorted(s for s, v in man["hold_coin"].items() if v.get("rows"))
    bt_new = all_block_trades(new_syms, "hold_coin", [(x, y) for x, y in blocks if x >= "2025-01-01"])
    rep = {"run_at": pd.Timestamp.now("UTC").isoformat(), "variants": {}}
    for w, months in C.WINDOWS.items():
        for ss in C.SIDE_SETS:
            periods, oos, oos_new = walk(bt, bt_new, blocks, months, ss)
            s = summarize(oos, periods[0]["period"], C.LAST_END, full=True) if len(oos) else {"trades": 0}
            sn = summarize(oos_new, "2025-01-01", C.LAST_END) if len(oos_new) else {"trades": 0}
            nonneg = float(np.mean([p["net_pct"] >= 0 for p in periods]))
            v = {"periods": periods, "oos": s, "new_coins_2025_2026": sn, "share_nonneg_periods": round(nonneg, 3),
                 "cash_periods": int(sum(p["selected"] == "空仓" for p in periods))}
            if (w, ss) == (C.PRIMARY_WINDOW, C.PRIMARY_SIDES):
                G = C.WF_GATES
                v["gates"] = {f"平均 R ≥ {G['min_avg_R']}": (s.get("avg_R") or -9) >= G["min_avg_R"],
                              f"Profit Factor ≥ {G['min_pf']}": (s.get("profit_factor") or 0) >= G["min_pf"],
                              f"最大回撤 ≤ {G['max_dd_pct']}%": (s.get("portfolio_max_drawdown_pct") or 999) <= G["max_dd_pct"],
                              f"不亏的半年占比 ≥ {G['min_share_nonneg_periods']:.0%}": nonneg >= G["min_share_nonneg_periods"],
                              "新币 2025–2026 平均 R > 0": (sn.get("avg_R") or -9) > 0}
                v["passed"] = bool(all(v["gates"].values()))
            rep["variants"][f"{w}|{ss}"] = v
    # 参照：固定使用 v1 选出的配置（4h 排列成形 3×ATR，不再重新选择）
    ref = (("4h", "M_align", "atr3", "none", 0.0, "both"))
    rt = pd.concat([bt[(ref, x)] for x, _ in blocks if (ref, x) in bt and x >= "2021-07-01"], ignore_index=True)
    rep["reference_fixed_v1_config"] = summarize(rt, "2021-07-01", C.LAST_END)
    out.write_text(json.dumps(rep, indent=2, ensure_ascii=False, default=str))
    P = rep["variants"][f"{C.PRIMARY_WINDOW}|{C.PRIMARY_SIDES}"]
    L = ["# v3 滚动优化报告（只用历史数据、不泄露未来）", "",
         "每半年只用此前已结束的区块选配置，交易下一个半年；没有赚钱的候选就空仓。止盈固定 = 3 × 止损。", "",
         "## 主方案：12 个月窗口、多空都做（108 个候选）", "", "| 门槛 | 结果 |", "|---|---|"]
    L += [f"| {k} | {'通过' if ok else '未通过'} |" for k, ok in P["gates"].items()]
    L += ["", f"**结论：{'通过' if P['passed'] else '未通过'}**", "", "| 半年 | 选中配置 | 训练期平均 R | 交易数 | 平均 R | 组合净 % | 新币净 % |",
          "|---|---|---|---|---|---|---|"]
    for p in P["periods"]:
        sel = p["selected"] if isinstance(p["selected"], str) else "/".join(str(p["selected"][d]) for d in DIMS)
        L.append(f"| {p['period'][:7]} | {sel} | {p['train_avg_R']} | {p['trades']} | {p['avg_R']} | {p['net_pct']} | {p['new_coin_net_pct']} |")
    s = P["oos"]
    L += ["", "| 指标 | 数值 |", "|---|---|"] + [f"| {k} | {s.get(k)} |" for k in (
        "trades", "tp_rate", "win_rate", "avg_R", "avg_cost_R", "realized_payoff", "profit_factor", "portfolio_net_return_pct",
        "portfolio_max_drawdown_pct", "portfolio_net_excl_top10_pct", "max_consecutive_losses")]
    L += ["", f"新币 2025–2026（同期选出的配置原样套用）：{P['new_coins_2025_2026']}", "",
          "## 敏感性（仅报告，不参与判定）", "", "| 窗口 / 方向 | 交易数 | 平均 R | PF | 组合净 % | 回撤 % | 空仓半年 | 新币平均 R |", "|---|---|---|---|---|---|---|---|"]
    for k, v in rep["variants"].items():
        o = v["oos"]; n = v["new_coins_2025_2026"]
        L.append(f"| {k} | {o.get('trades')} | {o.get('avg_R')} | {o.get('profit_factor')} | {o.get('portfolio_net_return_pct')} | "
                 f"{o.get('portfolio_max_drawdown_pct')} | {v['cash_periods']} | {n.get('avg_R')} |")
    r = rep["reference_fixed_v1_config"]
    L += ["", f"参照（固定 4h 排列成形 3×ATR，不重新选择，2021-07 起）：交易 {r['trades']}，平均 R {r['avg_R']}，"
          f"组合 {r['portfolio_net_return_pct']}%，回撤 {r['portfolio_max_drawdown_pct']}%", ""]
    (C.ARTIFACT_DIR_V3 / "WALKFORWARD_REPORT.md").write_text("\n".join(L))
    print("\n".join(L))


if __name__ == "__main__":
    main()
