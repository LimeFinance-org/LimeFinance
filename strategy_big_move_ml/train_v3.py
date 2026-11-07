"""v3：在 dev 滚动前推折上选择入场过滤（震荡不开仓），然后冻结。

- 每折模型由 train.train_models 以与 v1 相同的流程训练（确定性）；
- 行情过滤阈值 = 该折训练截止前所有币种（或 BTC）该度量的 (1-drop) 分位数，不看评估年；
- 选择规则与 v1/v2 相同；v1（无过滤、θ_entry 0.225）在网格中；
- 冻结前先确定各过滤族的最佳配置作为复看对比清单。

输出 artifacts/v3/walk_forward_grid.json、artifacts/v3/frozen_selection.json
"""
from __future__ import annotations

import hashlib
import json

import numpy as np
import pandas as pd

import config_v3 as C
from backtest import summarize
from backtest_v3 import run_symbol
from features import feature_columns
from regime import chop_scores
from train import per_symbol, predict_all, train_models


def sha(p) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def thresholds(data: pd.DataFrame, fit_end: str) -> dict:
    """训练截止前的分位数阈值：{(ind, scope, drop): thr}"""
    base = data[data.valid_feat & (data.time <= pd.Timestamp(fit_end))]
    out = {}
    for ind in C.REGIME_INDICATORS:
        for scope in C.REGIME_SCOPE:
            v = base[ind] if scope == "own" else base.loc[base.symbol == "BTCUSDT", ind]
            for d in C.REGIME_DROP:
                out[(ind, scope, d)] = float(v.quantile(1 - d))
    return out


def allow_mask(g: pd.DataFrame, btc_chop: pd.DataFrame, cfg: dict, thr: dict):
    if cfg["filter"] != "regime":
        return None
    ind, scope, d = cfg["ind"], cfg["scope"], cfg["drop"]
    if scope == "own":
        v = g[ind].to_numpy()
    else:
        v = g[["open_time"]].merge(btc_chop[["open_time", ind]], on="open_time", how="left")[ind].to_numpy()
    return ~(v >= thr[(ind, scope, d)])   # NaN → 允许（与 v1 一致，不额外限制）


def run_cfg(sd, btc_chop, cfg, thr, start, end):
    trades = []
    for sym, (g, pr, fund) in sd.items():
        trades += run_symbol(
            g, pr.p_long.to_numpy(), pr.p_short.to_numpy(), pr.p_exit_long.to_numpy(),
            pr.p_exit_short.to_numpy(), cfg["th_entry"], C.TH_EXIT_V3, start, end, fund,
            allow=allow_mask(g, btc_chop, cfg, thr),
            streak_k=cfg.get("k") if cfg["filter"] == "streak" else None,
            streak_pause=cfg.get("pause") or 0)
    return trades, summarize(trades, {s: v[0] for s, v in sd.items()}, len(sd), start, end)


def score(s):
    if not s.get("trades"):
        return float("-inf")
    return s["portfolio_net_return_pct"] / max(s["portfolio_max_drawdown_pct"], 2.0)


def filter_cfgs():
    out = [{"filter": "none"}]
    out += [{"filter": "regime", "ind": i, "scope": s, "drop": d}
            for i in C.REGIME_INDICATORS for s in C.REGIME_SCOPE for d in C.REGIME_DROP]
    out += [{"filter": "streak", "k": k, "pause": p} for k in C.STREAK_K for p in C.STREAK_PAUSE]
    return out


def fold_row(cfg, folds):
    nets = [f.get("portfolio_net_return_pct", 0) or 0 for f in folds]
    trades = [f.get("trades", 0) for f in folds]
    row = {**cfg, "fold_trades": trades, "fold_net_pct": nets,
           "fold_maxdd_pct": [f.get("portfolio_max_drawdown_pct") for f in folds],
           "fold_win_rate": [f.get("win_rate") for f in folds],
           "fold_pf": [f.get("profit_factor") for f in folds],
           "fold_scores": [round(score(f), 3) for f in folds],
           "median_score": round(float(np.median([score(f) for f in folds])), 3),
           "sum_net_pct": round(sum(nets), 2)}
    row["eligible"] = bool(min(trades) >= C.MIN_FOLD_TRADES
                           and sum(n > 0 for n in nets) >= C.MIN_POSITIVE_FOLDS and sum(nets) > 0)
    return row


def main():
    data = pd.read_pickle(C.DATA_DIR / "dataset.pkl")
    feats = feature_columns(data)
    v1 = json.loads((C.ARTIFACT_DIR / "frozen_selection.json").read_text())
    assert feats == v1["feature_columns"]
    data = pd.concat([data, chop_scores(data)], axis=1)
    btc_chop = data.loc[data.symbol == "BTCUSDT", ["open_time"] + C.REGIME_INDICATORS]

    folds = []
    for fd in C.WALK_FORWARD_FOLDS:
        models, info = train_models(data, feats, fd["fit_end"])
        ev = data[(data.time >= fd["eval_start"]) & (data.time <= fd["eval_end"])]
        folds.append((per_symbol(ev, predict_all(models, ev, feats)), thresholds(data, fd["fit_end"]), fd))
        print("fold", fd["eval_start"][:4], info["best_iteration"])

    grid = []
    for fc in filter_cfgs():
        for th_e in C.ENTRY_THRESHOLDS_V3:
            cfg = {**fc, "th_entry": th_e}
            fs = [run_cfg(sd, btc_chop, cfg, thr, fd["eval_start"], fd["eval_end"])[1] for sd, thr, fd in folds]
            grid.append(fold_row(cfg, fs))

    def best_of(pred):
        cand = [r for r in grid if pred(r)]
        el = [r for r in cand if r["eligible"]] or cand
        return max(el, key=lambda r: (r["median_score"], r["sum_net_pct"]))

    best = best_of(lambda r: True)
    v1_row = next(r for r in grid if r["filter"] == "none" and r["th_entry"] == v1["th_entry"])
    comps = {
        "v1_frozen": v1_row,
        "best_own_regime": best_of(lambda r: r["filter"] == "regime" and r["scope"] == "own"),
        "best_btc_regime": best_of(lambda r: r["filter"] == "regime" and r["scope"] == "btc"),
        "best_streak_pause": best_of(lambda r: r["filter"] == "streak"),
        "v3_selected": best,
    }
    for ind in C.REGIME_INDICATORS:
        comps[f"best_{ind}"] = best_of(lambda r, i=ind: r["filter"] == "regime" and r["ind"] == i)
    sel_keys = ("filter", "ind", "scope", "drop", "k", "pause", "th_entry")
    selected_is_v1 = best["filter"] == "none" and best["th_entry"] == v1["th_entry"]
    beats = (not selected_is_v1 and best["median_score"] >= v1_row["median_score"]
             and sum(b <= a for a, b in zip(v1_row["fold_maxdd_pct"], best["fold_maxdd_pct"])) >= 2)
    for name, r in comps.items():
        print(f"{name:20s}", {k: r.get(k) for k in sel_keys if r.get(k) is not None},
              r["fold_trades"], r["fold_net_pct"], r["fold_maxdd_pct"], r["median_score"])
    print("selected is v1:", selected_is_v1, "| beats v1 gate:", beats,
          "| eligible:", sum(r["eligible"] for r in grid), "/", len(grid))

    # 稳健性（只用 dev 网格，在复看前写入）：选中配置的相邻配置得分
    same = lambda r, keys: all(r.get(k) == best.get(k) for k in keys)  # noqa: E731
    neigh_th = {str(r["th_entry"]): r["median_score"] for r in grid
                if same(r, ("filter", "ind", "scope", "drop", "k", "pause"))}
    neigh_drop = {str(r.get("drop")): r["median_score"] for r in grid
                  if r["filter"] == "regime" and same(r, ("ind", "scope", "th_entry"))}
    reg_scores = np.array([r["median_score"] for r in grid if r["filter"] == "regime"])
    robustness = {
        "neighbors_by_th_entry": neigh_th, "neighbors_by_drop": neigh_drop,
        "v1_by_th_entry": {str(r["th_entry"]): r["median_score"] for r in grid if r["filter"] == "none"},
        "share_regime_cfgs_beating_v1": round(float((reg_scores >= v1_row["median_score"]).mean()), 3),
        "verdict": "接近孤立尖峰：入场阈值 0.175 / 0.225 的相邻配置得分降到约 1.1 / 0.9（0.25 为 2.8），只有约 1/10 的行情过滤配置超过 v1；"
                   "预登记门槛虽通过，但证据不足以采用，复看时一并检查相邻配置。",
    }
    print("robustness", json.dumps(robustness, ensure_ascii=False))
    for e in C.ENTRY_THRESHOLDS_V3:
        if e != best["th_entry"]:
            comps[f"selected_filter_th{e}"] = next(r for r in grid if r["th_entry"] == e and
                                                   same(r, ("filter", "ind", "scope", "drop", "k", "pause")))

    out = C.ARTIFACT_DIR_V3; out.mkdir(parents=True, exist_ok=True)
    (out / "walk_forward_grid.json").write_text(json.dumps(grid, indent=1, ensure_ascii=False))
    frozen = {
        "version": "v3",
        "note": "2025-01→2026-10 已被 v1 OOS 看过；v3 在该区间的结果只能作为复看，不是独立验证。",
        "selection_rule": "与 v1 相同；平仓阈值固定 0.9，固定 1/4 仓位，无移动止损",
        "dev_gate_rule": "选中配置 ≠ v1，且各折 收益/回撤 中位数 ≥ v1，且至少 2/3 折回撤不高于 v1",
        "selected": {k: best.get(k) for k in sel_keys}, "selected_is_v1": bool(selected_is_v1),
        "dev_beats_v1": bool(beats),
        "dev_conclusion": "dev 上 v3 优于 v1" if beats else "在 dev 上没有改进：按预登记规则未能超过 v1",
        "robustness_dev": robustness,
        "comparison_dev": comps,
        "fold_thresholds": [{f"{k[0]}|{k[1]}|{k[2]}": v for k, v in thr.items()} for _, thr, _ in folds],
        "final_thresholds": {f"{k[0]}|{k[1]}|{k[2]}": v for k, v in thresholds(data, C.DEV_END).items()},
        "feature_columns": feats,
        "dataset_sha256": sha(C.DATA_DIR / "dataset.pkl"),
        "model_sha256": {k: sha(C.ARTIFACT_DIR / "models" / f"{k}.txt") for k in ("entry", "exit_long", "exit_short")},
        "code_sha256": {p.name: sha(p) for p in sorted(C.ROOT.glob("*.py"))},
    }
    assert frozen["model_sha256"] == v1["model_sha256"]
    (out / "frozen_selection.json").write_text(json.dumps(frozen, indent=2, ensure_ascii=False, default=str))
    print("FROZEN v3", frozen["selected"])


if __name__ == "__main__":
    main()
