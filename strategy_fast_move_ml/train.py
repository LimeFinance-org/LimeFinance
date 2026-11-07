"""第二步：训练分钟级开仓 / 平仓模型，在 dev 的 4 个半年折上选择阈值，然后冻结。

模型（LightGBM，四个币合并）
- entry      : 三分类 0 观望 / 1 急涨开仓区 / 2 急跌开仓区；观望样本抽 NEG_SAMPLE 并按 1/NEG_SAMPLE 加权
- exit_long  : 二分类，多单是否该平；exit_short 对称；均匀抽 EXIT_SAMPLE

防泄漏：训练行的时间与所属行情段结束时间都 ≤ fit_end；最后 ES_MONTHS 个月做早停，
拟合集只保留行情段在早停集开始前结束的行。test（2025-01 起）不参与训练、早停和选择。

选择规则（预先登记）
- 每折得分 = 组合净收益 / max(最大回撤, 2%)；配置得分 = 4 折中位数；
- 平滑得分 = 同一 (θ_exit, 止损) 下，入场阈值相邻（含自身）配置得分的平均；
- 合格：每折交易 ≥ MIN_FOLD_TRADES，≥ MIN_POSITIVE_FOLDS 折净收益为正，合计 > 0；
- 合格者中取平滑得分最高者；无合格者则标记 dev 未通过（仍记录最高者）。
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

PARAMS = dict(learning_rate=0.05, num_leaves=63, min_data_in_leaf=1000, feature_fraction=0.7,
              bagging_fraction=0.7, bagging_freq=1, lambda_l2=10.0, verbose=-1,
              seed=C.RANDOM_SEED, num_threads=4, deterministic=True)


def sha(p) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def load_all() -> pd.DataFrame:
    return pd.concat([pd.read_parquet(C.DATA_DIR / f"ds_{s}.parquet") for s in C.SYMBOLS], ignore_index=True)


def _fit(fit, es, feats, target, multiclass, w_fit=None, w_es=None):
    p = dict(PARAMS)
    p.update(objective="multiclass", num_class=3, metric="multi_logloss") if multiclass else \
        p.update(objective="binary", metric="binary_logloss")
    dtr = lgb.Dataset(fit[feats], fit[target].astype(int), weight=w_fit, free_raw_data=True)
    dva = lgb.Dataset(es[feats], es[target].astype(int), weight=w_es, reference=dtr)
    return lgb.train(p, dtr, num_boost_round=2000, valid_sets=[dva],
                     callbacks=[lgb.early_stopping(100, verbose=False)])


def train_models(data: pd.DataFrame, feats: list[str], fit_end: str):
    rng = np.random.default_rng(C.RANDOM_SEED)
    fe = pd.Timestamp(fit_end)
    es_start = (fe + pd.Timedelta(minutes=1)) - pd.DateOffset(months=C.ES_MONTHS)
    base = data[data.valid_feat & data.entry.notna() & (data.time <= fe) & (data.leg_end_time <= fe)]
    es = base[base.time >= es_start]
    fit = base[(base.time < es_start) & (base.leg_end_time < es_start)]

    def neg_sample(df):
        keep = (df.entry != 0).to_numpy() | (rng.random(len(df)) < C.NEG_SAMPLE)
        d = df[keep]
        return d, np.where(d.entry.to_numpy() == 0, 1 / C.NEG_SAMPLE, 1.0)

    f_e, w_f = neg_sample(fit); e_e, w_e = neg_sample(es)
    models = {"entry": _fit(f_e, e_e, feats, "entry", True, w_f, w_e)}
    f_x = fit[rng.random(len(fit)) < C.EXIT_SAMPLE]; e_x = es[rng.random(len(es)) < C.EXIT_SAMPLE]
    for k in ("exit_long", "exit_short"):
        models[k] = _fit(f_x, e_x, feats, k, False)
    info = {"fit_end": fit_end, "es_start": str(es_start), "fit_rows_entry": len(f_e), "fit_rows_exit": len(f_x),
            "best_iteration": {k: int(m.best_iteration) for k, m in models.items()}}
    return models, info


def predict_all(models, df, feats) -> pd.DataFrame:
    X = df[feats]
    pe = models["entry"].predict(X, num_iteration=models["entry"].best_iteration)
    return pd.DataFrame({
        "p_long": pe[:, 1], "p_short": pe[:, 2],
        "p_exit_long": models["exit_long"].predict(X, num_iteration=models["exit_long"].best_iteration),
        "p_exit_short": models["exit_short"].predict(X, num_iteration=models["exit_short"].best_iteration),
    }, index=df.index)


def per_symbol(df, pr) -> dict:
    out = {}
    for sym, g in df.groupby("symbol", sort=False):
        g = g.sort_values("time")
        out[sym] = (g.reset_index(drop=True), pr.loc[g.index].reset_index(drop=True), load_funding(sym))
    return out


def backtest(sd, th_e, th_x, stop_k, start, end, full=False, slippage=None):
    trades = [run_symbol(g, pr, th_e, th_x, stop_k, start, end, f, slippage) for g, pr, f in sd.values()]
    tr = pd.concat(trades, ignore_index=True)
    return tr, summarize(tr, {s: v[0] for s, v in sd.items()}, len(sd), start, end, full=full)


def auc_diag(df, pr):
    m = df.entry.notna() & df.valid_feat
    d, p = df[m], pr[m]
    f = lambda y, s: round(float(roc_auc_score(y, s)), 4) if y.nunique() > 1 else None  # noqa: E731
    return {"auc_long_zone": f(d.entry == 1, p.p_long), "auc_short_zone": f(d.entry == 2, p.p_short),
            "auc_exit_long": f(d.exit_long, p.p_exit_long), "auc_exit_short": f(d.exit_short, p.p_exit_short)}


def score(s):
    if not s.get("trades"):
        return float("-inf")
    return s["portfolio_net_return_pct"] / max(s["portfolio_max_drawdown_pct"], 2.0)


def _git_rev():
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=C.ROOT, text=True).strip()
    except Exception:
        return "unknown"


def main():
    data = load_all()
    feats = feature_columns(data)
    print("rows", len(data), "features", len(feats))
    fold_res, fold_info = [], []
    for fd in C.WALK_FORWARD_FOLDS:
        models, info = train_models(data, feats, fd["fit_end"])
        ev = data[(data.time >= fd["eval_start"]) & (data.time <= fd["eval_end"])]
        pr = predict_all(models, ev, feats)
        info.update(auc_diag(ev, pr))
        info["p_long_q90_q99_q999"] = pr.p_long.quantile([.9, .99, .999]).round(3).tolist()
        info["p_short_q90_q99_q999"] = pr.p_short.quantile([.9, .99, .999]).round(3).tolist()
        fold_info.append(info)
        print("fold", fd["eval_start"], json.dumps(info, ensure_ascii=False))
        sd = per_symbol(ev, pr)
        res = {}
        for e in C.ENTRY_THRESHOLDS:
            for x in C.EXIT_THRESHOLDS:
                for k in C.STOP_SIGMA:
                    res[(e, x, k)] = backtest(sd, e, x, k, fd["eval_start"], fd["eval_end"])[1]
        fold_res.append(res)
        del ev, pr, sd

    grid = {}
    for key in fold_res[0]:
        fs = [fr[key] for fr in fold_res]
        nets = [f.get("portfolio_net_return_pct", 0) or 0 for f in fs]
        trades = [f.get("trades", 0) for f in fs]
        grid[key] = {
            "th_entry": key[0], "th_exit": key[1], "stop_sigma": key[2],
            "fold_trades": trades, "fold_net_pct": nets,
            "fold_maxdd_pct": [f.get("portfolio_max_drawdown_pct") for f in fs],
            "fold_win_rate": [f.get("win_rate") for f in fs], "fold_pf": [f.get("profit_factor") for f in fs],
            "fold_trades_per_day": [f.get("trades_per_day") for f in fs],
            "median_score": round(float(np.median([score(f) for f in fs])), 3),
            "sum_net_pct": round(sum(nets), 2),
            "eligible": bool(min(trades) >= C.MIN_FOLD_TRADES and sum(n > 0 for n in nets) >= C.MIN_POSITIVE_FOLDS
                             and sum(nets) > 0),
        }
    ents = C.ENTRY_THRESHOLDS
    for (e, x, k), r in grid.items():
        i = ents.index(e)
        nb = [grid[(ents[j], x, k)]["median_score"] for j in (i - 1, i, i + 1) if 0 <= j < len(ents)]
        nb = [v if np.isfinite(v) else -10.0 for v in nb]
        r["smoothed_score"] = round(float(np.mean(nb)), 3)
    rows = list(grid.values())
    for r in sorted(rows, key=lambda r: -r["smoothed_score"])[:12]:
        print({k: r[k] for k in ("th_entry", "th_exit", "stop_sigma", "fold_trades", "fold_net_pct",
                                 "fold_maxdd_pct", "median_score", "smoothed_score", "eligible")})
    eligible = [r for r in rows if r["eligible"]]
    best = max(eligible or rows, key=lambda r: (r["smoothed_score"], r["median_score"]))
    print("SELECTED", best, "dev_passed", bool(eligible))

    models, final_info = train_models(data, feats, C.DEV_END)
    mdir = C.ARTIFACT_DIR / "models"; mdir.mkdir(parents=True, exist_ok=True)
    for k, m in models.items():
        m.save_model(str(mdir / f"{k}.txt"), num_iteration=m.best_iteration)
    imp = models["entry"].feature_importance("gain")
    final_info["entry_top_features"] = [(f, round(float(v), 1)) for f, v in
                                        sorted(zip(feats, imp), key=lambda x: -x[1])[:20]]
    frozen = {
        "selection_rule": "4 个半年折；配置得分=各折 净收益/max(回撤,2%) 中位数；平滑得分=相邻入场阈值（含自身）平均；"
                          "合格=每折交易≥MIN_FOLD_TRADES、≥MIN_POSITIVE_FOLDS 折为正、合计>0；合格者中取平滑得分最高",
        "dev_passed": bool(eligible),
        "th_entry": best["th_entry"], "th_exit": best["th_exit"], "stop_sigma": best["stop_sigma"],
        "selected_row": best, "walk_forward_folds": fold_info, "final_model": final_info,
        "feature_columns": feats,
        "config": {k: getattr(C, k) for k in dir(C) if k.isupper() and not k.endswith("_DIR") and k != "ROOT"},
        "dataset_sha256": {s: sha(C.DATA_DIR / f"ds_{s}.parquet") for s in C.SYMBOLS},
        "manifest_sha256": sha(C.DATA_DIR / "manifest.json"),
        "model_sha256": {k: sha(mdir / f"{k}.txt") for k in models},
        "code_sha256": {p.name: sha(p) for p in sorted(C.ROOT.glob("*.py"))},
        "git_head_at_freeze": _git_rev(),
    }
    (C.ARTIFACT_DIR / "walk_forward_grid.json").write_text(json.dumps(rows, indent=1, ensure_ascii=False))
    (C.ARTIFACT_DIR / "frozen_selection.json").write_text(json.dumps(frozen, indent=2, ensure_ascii=False, default=str))
    print("final", json.dumps({k: v for k, v in final_info.items() if k != "entry_top_features"}))


if __name__ == "__main__":
    main()
