"""v2：在 dev 滚动前推折上选择 移动止损 + 风险定额仓位 + 开/平仓阈值，然后冻结。

- 每折模型由 v1 的 train.train_models 以相同流程训练（确定性，与 v1 选择时完全相同的模型）；
- 只看 2022 / 2023 / 2024 三个评估年，2025-01 之后的数据不参与；
- 选择规则与 v1 相同；另外在同一套折模型上计算 v1 冻结配置和两个消融，
  用 config_v2 中预先登记的门槛判断 v2 是否优于 v1。
- 最终模型直接沿用 artifacts/models（v1 冻结模型，同一流程），记录其摘要。

输出 artifacts/v2/walk_forward_grid.json、artifacts/v2/frozen_selection.json
"""
from __future__ import annotations

import hashlib
import json

import numpy as np
import pandas as pd

import config_v2 as C
from backtest_v2 import run_symbol, summarize
from features import feature_columns
from train import per_symbol, predict_all, train_models


def sha(p) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def run_cfg(sd, cfg, start, end):
    trades = []
    for sym, (g, pr, fund) in sd.items():
        trades += run_symbol(g, pr.p_long.to_numpy(), pr.p_short.to_numpy(), pr.p_exit_long.to_numpy(),
                             pr.p_exit_short.to_numpy(), cfg["th_entry"], cfg["th_exit"], start, end, fund,
                             trail=cfg["trail"], act=cfg["act"], sizing=cfg["sizing"], n_sym=len(sd))
    return trades, summarize(trades, {s: v[0] for s, v in sd.items()}, start, end)


def score(s):
    if not s.get("trades"):
        return float("-inf")
    return s["portfolio_net_return_pct"] / max(s["portfolio_max_drawdown_pct"], 2.0)


def fold_row(cfg, folds):
    nets = [f.get("portfolio_net_return_pct", 0) or 0 for f in folds]
    trades = [f.get("trades", 0) for f in folds]
    row = {**cfg, "fold_trades": trades, "fold_net_pct": nets,
           "fold_maxdd_pct": [f.get("portfolio_max_drawdown_pct") for f in folds],
           "fold_win_rate": [f.get("win_rate") for f in folds],
           "fold_pf": [f.get("profit_factor") for f in folds],
           "fold_max_gross": [f.get("max_gross_exposure") for f in folds],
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

    trail_opts = [(None, None)] + [(t, a) for t in C.TRAIL_GRID if t is not None for a in C.ACT_GRID]
    grid_cfgs = [{"th_entry": e, "th_exit": x, "trail": t, "act": a, "sizing": z}
                 for e in C.ENTRY_THRESHOLDS_V2 for x in C.EXIT_THRESHOLDS_V2 for t, a in trail_opts
                 for z in C.SIZING_GRID]
    v1_cfg = {"th_entry": v1["th_entry"], "th_exit": v1["th_exit"], "trail": None, "act": None, "sizing": "fixed"}

    fold_sd = []
    for fd in C.WALK_FORWARD_FOLDS:
        models, info = train_models(data, feats, fd["fit_end"])
        ev = data[(data.time >= fd["eval_start"]) & (data.time <= fd["eval_end"])]
        fold_sd.append((per_symbol(ev, predict_all(models, ev, feats)), fd))
        print("fold", fd["eval_start"][:4], info["best_iteration"])

    def evaluate(cfg):
        return [run_cfg(sd, cfg, fd["eval_start"], fd["eval_end"])[1] for sd, fd in fold_sd]

    grid = []
    for cfg in grid_cfgs:
        grid.append(fold_row(cfg, evaluate(cfg)))
    eligible = [r for r in grid if r["eligible"]]
    pool = eligible or grid
    best = max(pool, key=lambda r: (r["median_score"], r["sum_net_pct"]))
    best_cfg = {k: best[k] for k in ("th_entry", "th_exit", "trail", "act", "sizing")}

    v1_row = next(r for r in grid if all(r[k] == v1_cfg[k] for k in ("th_entry", "th_exit", "trail", "sizing")))
    # 消融：在网格内按同一规则，分别只允许某一项改动时的最佳配置
    def best_of(pred):
        cand = [r for r in grid if pred(r)]
        el = [r for r in cand if r["eligible"]] or cand
        return max(el, key=lambda r: (r["median_score"], r["sum_net_pct"]))
    abl_risk = best_of(lambda r: r["trail"] is None and r["sizing"] == "risk")
    abl_capped = best_of(lambda r: r["trail"] is None and r["sizing"] == "risk_capped")
    abl_trail = best_of(lambda r: r["trail"] is not None and r["sizing"] == "fixed")
    abl_v1_retuned = best_of(lambda r: r["trail"] is None and r["sizing"] == "fixed")
    abl_combined = best_of(lambda r: r["trail"] is not None and r["sizing"] != "fixed")

    selected_is_v1 = all(best_cfg[k] == v1_cfg[k] for k in ("th_entry", "th_exit", "trail", "sizing"))
    beats = (not selected_is_v1 and best["median_score"] >= v1_row["median_score"]
             and sum(b <= a for a, b in zip(v1_row["fold_maxdd_pct"], best["fold_maxdd_pct"])) >= 2)
    comps = {"v1_frozen": v1_row, "v1_rule_on_reduced_grid": abl_v1_retuned,
             "only_risk_sizing": abl_risk, "only_risk_capped": abl_capped,
             "only_trailing": abl_trail, "trailing_plus_sizing": abl_combined, "v2_selected": best}
    for name, r in comps.items():
        print(name, {k: r[k] for k in ("th_entry", "th_exit", "trail", "act", "sizing", "fold_trades",
                                       "fold_net_pct", "fold_maxdd_pct", "fold_max_gross", "median_score")})
    print("selected is v1:", selected_is_v1, "| v2 beats v1 on dev gate:", beats,
          "| eligible candidates:", len(eligible))

    out = C.ARTIFACT_DIR_V2; out.mkdir(parents=True, exist_ok=True)
    (out / "walk_forward_grid.json").write_text(json.dumps(grid, indent=1, ensure_ascii=False))
    frozen = {
        "version": "v2",
        "note": "2025-01→2026-10 已被 v1 OOS 看过；v2 在该区间的结果只能作为复看，不是独立验证。",
        "selection_rule": "与 v1 相同（每折交易≥15、≥2/3 折为正、合计>0；取各折 收益/max(回撤,2%) 中位数最高）",
        "dev_gate_rule": "v2 中位数得分 ≥ v1 冻结配置，且至少 2/3 折回撤不高于 v1（同一套折模型）",
        "dev_eligible": bool(eligible), "dev_beats_v1": bool(beats), "selected_is_v1": bool(selected_is_v1),
        "dev_conclusion": "在 dev 上没有改进：按预登记规则选中的仍是 v1 配置" if selected_is_v1 or not beats
                          else "dev 上 v2 优于 v1",
        "selected": best_cfg, "selected_row": best,
        "comparison_dev": comps,
        "risk_per_trade": C.RISK_PER_TRADE, "max_pos_weight": C.MAX_POS_WEIGHT,
        "feature_columns": feats,
        "dataset_sha256": sha(C.DATA_DIR / "dataset.pkl"),
        "model_sha256": {k: sha(C.ARTIFACT_DIR / "models" / f"{k}.txt") for k in ("entry", "exit_long", "exit_short")},
        "code_sha256": {p.name: sha(p) for p in sorted(C.ROOT.glob("*.py"))},
    }
    assert frozen["model_sha256"] == v1["model_sha256"], "最终模型与 v1 冻结模型不一致"
    (out / "frozen_selection.json").write_text(json.dumps(frozen, indent=2, ensure_ascii=False, default=str))
    print("FROZEN v2", best_cfg)


if __name__ == "__main__":
    main()
