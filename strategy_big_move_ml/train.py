"""第二步：训练开仓/平仓模型，用 dev 区间的滚动前推选择阈值，然后冻结。

模型（LightGBM，多币种合并训练，特征全部无量纲）
- entry      : 三分类 0 观望 / 1 做多区 / 2 做空区（来自大涨大跌标注）
- exit_long  : 二分类，多单是否该平（大涨已走完 ≥80% 或已进入下跌段）
- exit_short : 二分类，空单是否该平

训练流程 train_models(fit_end)
- 只用 time ≤ fit_end 且所属行情段结束时间 ≤ fit_end 的行（标签不偷看 fit_end 之后）；
- 最后 ES_MONTHS 个月做早停集，其余做拟合集；拟合集只保留行情段在早停集开始前结束的行（purge）。

阈值选择
- 3 个滚动前推折（评估 2022、2023、2024 各一整年），每折模型只用该年之前的数据；
- 预先登记规则：每折交易数 ≥ MIN_FOLD_TRADES、≥ MIN_POSITIVE_FOLDS 折净收益为正、
  合并净收益 > 0 的候选中，取各折 [净收益/max(最大回撤,2%)] 中位数最高者。
- 最终模型用同一流程、fit_end = DEV_END 训练；test 区间从不参与训练、早停或选择。

输出 artifacts/models/*.txt、artifacts/frozen_selection.json、artifacts/walk_forward_grid.json
"""
from __future__ import annotations

import hashlib
import json
import subprocess

import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.metrics import roc_auc_score

import config as C
from backtest import run_symbol, summarize
from features import feature_columns, load_funding

PARAMS = dict(
    learning_rate=0.03, num_leaves=31, min_data_in_leaf=400, feature_fraction=0.6,
    bagging_fraction=0.7, bagging_freq=1, lambda_l2=5.0, max_depth=-1,
    verbose=-1, seed=C.RANDOM_SEED, num_threads=4, deterministic=True,
)
TARGETS = {"entry": True, "exit_long": False, "exit_short": False}  # name -> multiclass


def _file_sha(p) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _git_rev() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=C.ROOT, text=True).strip()
    except Exception:
        return "unknown"


def _fit_one(fit_rows, es_rows, feats, target, multiclass):
    params = dict(PARAMS)
    if multiclass:
        params.update(objective="multiclass", num_class=3, metric="multi_logloss")
    else:
        params.update(objective="binary", metric="binary_logloss")
    dtr = lgb.Dataset(fit_rows[feats], fit_rows[target].astype(int))
    dva = lgb.Dataset(es_rows[feats], es_rows[target].astype(int), reference=dtr)
    return lgb.train(params, dtr, num_boost_round=3000, valid_sets=[dva],
                     callbacks=[lgb.early_stopping(150, verbose=False)])


def train_models(data: pd.DataFrame, feats: list[str], fit_end: str) -> tuple[dict, dict]:
    fe = pd.Timestamp(fit_end)
    es_start = (fe + pd.Timedelta(hours=1)) - pd.DateOffset(months=C.ES_MONTHS)
    base = data[data.valid_feat & data.entry.notna() & (data.time <= fe) & (data.leg_end_time <= fe)]
    es = base[base.time >= es_start]
    fit = base[(base.time < es_start) & (base.leg_end_time < es_start)]
    models = {k: _fit_one(fit, es, feats, k, mc) for k, mc in TARGETS.items()}
    info = {"fit_end": fit_end, "es_start": str(es_start), "fit_rows": len(fit), "es_rows": len(es),
            "best_iteration": {k: int(m.best_iteration) for k, m in models.items()}}
    return models, info


def predict_all(models: dict, data: pd.DataFrame, feats: list[str]) -> pd.DataFrame:
    X = data[feats]
    pe = models["entry"].predict(X, num_iteration=models["entry"].best_iteration)
    return pd.DataFrame({
        "p_long": pe[:, 1], "p_short": pe[:, 2],
        "p_exit_long": models["exit_long"].predict(X, num_iteration=models["exit_long"].best_iteration),
        "p_exit_short": models["exit_short"].predict(X, num_iteration=models["exit_short"].best_iteration),
    }, index=data.index)


def per_symbol(data: pd.DataFrame, probs: pd.DataFrame) -> dict:
    out = {}
    for sym, g in data.groupby("symbol", sort=False):
        g = g.sort_values("time")
        pr = probs.loc[g.index]
        out[sym] = (g.reset_index(drop=True), pr.reset_index(drop=True), load_funding(sym))
    return out


def backtest_period(sym_data: dict, th_e: float, th_x: float, start: str, end: str):
    trades = []
    for sym, (g, pr, fund) in sym_data.items():
        trades += run_symbol(g, pr.p_long.to_numpy(), pr.p_short.to_numpy(), pr.p_exit_long.to_numpy(),
                             pr.p_exit_short.to_numpy(), th_e, th_x, start, end, fund)
    bars = {s: v[0] for s, v in sym_data.items()}
    return trades, summarize(trades, bars, len(sym_data), start, end)


def auc_diag(rows: pd.DataFrame, pr: pd.DataFrame) -> dict:
    r = rows.entry.notna()
    rows, pr = rows[r], pr[r]
    f = lambda y, p: round(float(roc_auc_score(y, p)), 4) if y.nunique() > 1 else None  # noqa: E731
    return {"auc_long_zone": f(rows.entry == 1, pr.p_long), "auc_short_zone": f(rows.entry == 2, pr.p_short),
            "auc_exit_long": f(rows.exit_long, pr.p_exit_long), "auc_exit_short": f(rows.exit_short, pr.p_exit_short)}


def score(s: dict) -> float:
    if not s.get("trades"):
        return float("-inf")
    return s["portfolio_net_return_pct"] / max(s["portfolio_max_drawdown_pct"], 2.0)


def main() -> None:
    data = pd.read_pickle(C.DATA_DIR / "dataset.pkl")
    feats = feature_columns(data)
    assert not data.loc[data.split == "test", "time"].empty

    # ---------------- 滚动前推
    fold_results, fold_info = [], []
    for k, fd in enumerate(C.WALK_FORWARD_FOLDS):
        models, info = train_models(data, feats, fd["fit_end"])
        ev = data[(data.time >= fd["eval_start"]) & (data.time <= fd["eval_end"])]
        pr = predict_all(models, ev, feats)
        info["eval"] = f'{fd["eval_start"]} → {fd["eval_end"]}'
        info.update(auc_diag(ev[ev.valid_feat], pr[ev.valid_feat]))
        info["p_long_q50_q90_q99"] = pr.p_long.quantile([.5, .9, .99]).round(3).tolist()
        info["p_short_q50_q90_q99"] = pr.p_short.quantile([.5, .9, .99]).round(3).tolist()
        fold_info.append(info)
        print("fold", k, json.dumps(info, ensure_ascii=False))
        sd = per_symbol(ev, pr)
        res = {}
        for th_e in C.ENTRY_THRESHOLDS:
            for th_x in C.EXIT_THRESHOLDS:
                _, s = backtest_period(sd, th_e, th_x, fd["eval_start"], fd["eval_end"])
                res[(th_e, th_x)] = s
        fold_results.append(res)

    grid = []
    for th_e in C.ENTRY_THRESHOLDS:
        for th_x in C.EXIT_THRESHOLDS:
            folds = [fr[(th_e, th_x)] for fr in fold_results]
            nets = [f.get("portfolio_net_return_pct", 0) or 0 for f in folds]
            trades = [f.get("trades", 0) for f in folds]
            row = {
                "th_entry": th_e, "th_exit": th_x, "fold_trades": trades, "fold_net_pct": nets,
                "fold_maxdd_pct": [f.get("portfolio_max_drawdown_pct") for f in folds],
                "fold_win_rate": [f.get("win_rate") for f in folds],
                "fold_pf": [f.get("profit_factor") for f in folds],
                "fold_long_net_sum_pct": [f.get("long", {}).get("sum_net_pct") for f in folds],
                "fold_short_net_sum_pct": [f.get("short", {}).get("sum_net_pct") for f in folds],
                "fold_scores": [round(score(f), 3) for f in folds],
                "median_score": round(float(np.median([score(f) for f in folds])), 3),
                "sum_net_pct": round(sum(nets), 2),
            }
            row["eligible"] = bool(min(trades) >= C.MIN_FOLD_TRADES
                                   and sum(n > 0 for n in nets) >= C.MIN_POSITIVE_FOLDS
                                   and sum(nets) > 0)
            grid.append(row)
            print({k: row[k] for k in ("th_entry", "th_exit", "fold_trades", "fold_net_pct",
                                       "fold_maxdd_pct", "median_score", "eligible")})

    eligible = [r for r in grid if r["eligible"]]
    passed = bool(eligible)
    pool = eligible or [r for r in grid if min(r["fold_trades"]) >= C.MIN_FOLD_TRADES] or grid
    best = max(pool, key=lambda r: (r["median_score"], r["sum_net_pct"]))
    print("SELECTED", best, "dev_passed", passed)

    # ---------------- 最终模型（同一流程，fit_end = DEV_END）
    models, final_info = train_models(data, feats, C.DEV_END)
    mdir = C.ARTIFACT_DIR / "models"; mdir.mkdir(parents=True, exist_ok=True)
    for k, m in models.items():
        m.save_model(str(mdir / f"{k}.txt"), num_iteration=m.best_iteration)
    imp = models["entry"].feature_importance("gain")
    final_info["entry_top_features"] = [(f, round(float(v), 1)) for f, v in
                                        sorted(zip(feats, imp), key=lambda x: -x[1])[:20]]

    frozen = {
        "selection_rule": "每折交易数≥MIN_FOLD_TRADES、≥MIN_POSITIVE_FOLDS 折净收益为正、三折合计净收益>0 的候选中，"
                          "取各折 净收益/max(最大回撤,2%) 中位数最高者；无合格者时退回交易数达标中最高者并标记未通过",
        "dev_passed": passed,
        "th_entry": best["th_entry"], "th_exit": best["th_exit"],
        "selected_row": best,
        "walk_forward_folds": fold_info,
        "final_model": final_info,
        "feature_columns": feats,
        "config": {k: getattr(C, k) for k in dir(C) if k.isupper() and not k.endswith("_DIR") and k != "ROOT"},
        "dataset_sha256": _file_sha(C.DATA_DIR / "dataset.pkl"),
        "manifest_sha256": _file_sha(C.DATA_DIR / "manifest.json"),
        "model_sha256": {k: _file_sha(mdir / f"{k}.txt") for k in models},
        "code_sha256": {p.name: _file_sha(p) for p in sorted(C.ROOT.glob("*.py"))},
        "git_head_at_freeze": _git_rev(),
    }
    (C.ARTIFACT_DIR / "walk_forward_grid.json").write_text(json.dumps(grid, indent=2, ensure_ascii=False))
    (C.ARTIFACT_DIR / "frozen_selection.json").write_text(
        json.dumps(frozen, indent=2, ensure_ascii=False, default=str))
    print("final model", json.dumps({k: v for k, v in final_info.items() if k != "entry_top_features"}))


if __name__ == "__main__":
    np.random.seed(C.RANDOM_SEED)
    main()
