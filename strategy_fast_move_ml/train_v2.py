"""v2：减少假信号。在 dev 的 4 个半年折上比较 不确认 / 规则确认 / 二次确认模型，选择后冻结。

每折流程（fit_end 之前的数据，最后 ES_MONTHS 个月为早停集）
1. 第一阶段：train.train_models（开仓三分类 + 平多/平空，标签已去掉 ≤15 分钟事件）；
2. 第一阶段样本外概率：拟合窗口按时间切 OOF_BLOCKS 块，每块用其余块训练（轮数固定为第 1 步的最佳轮数），
   剔除块前后 OOF_PURGE_MIN 分钟和标签跨入该块的行；
3. 二次确认模型：候选 = 第一阶段 P(某方向) ≥ META_CAND_MIN_P 且大于另一方向；特征 = 按方向对齐的原特征
   + P(本方向) + P(反方向) + 方向；目标 = 三重障碍（先 +20σ 还是先 −10σ / 超时）。拟合用样本外候选，早停用早停集候选；
4. 评估半年：开仓需 P(方向) ≥ θ_entry，且（规则）满足 meta.rule_ok 或（模型）P(确认) ≥ θ_meta。

选择规则与 config_v2 中登记的一致；无合格者 → dev 未通过，不运行 OOS。
输出 artifacts/v2/models/*.txt、artifacts/v2/walk_forward_grid.json、artifacts/v2/frozen_selection.json
"""
from __future__ import annotations

import hashlib
import json

import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.metrics import roc_auc_score

import config_v2 as C
from features import feature_columns, load_funding
from meta import aligned, rule_ok
from train import PARAMS, backtest, predict_all, train_models

META_PARAMS = dict(PARAMS, num_leaves=31, min_data_in_leaf=300, learning_rate=0.03,
                   objective="binary", metric="binary_logloss")


def sha(p) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def load_all() -> pd.DataFrame:
    return pd.concat([pd.read_parquet(C.DATA_DIR / f"ds2_{s}.parquet") for s in C.SYMBOLS], ignore_index=True)


def _entry_fixed(rows, feats, rounds, rng):
    keep = (rows.entry != 0).to_numpy() | (rng.random(len(rows)) < C.NEG_SAMPLE)
    d = rows[keep]
    w = np.where(d.entry.to_numpy() == 0, 1 / C.NEG_SAMPLE, 1.0)
    p = dict(PARAMS, objective="multiclass", num_class=3, metric="multi_logloss")
    return lgb.train(p, lgb.Dataset(d[feats], d.entry.astype(int), weight=w), num_boost_round=max(rounds, 10))


def oof_stage1(data, feats, fit_end, es_start, rounds) -> pd.DataFrame:
    """拟合窗口内（time < es_start）所有有效行的第一阶段样本外概率。"""
    rng = np.random.default_rng(C.RANDOM_SEED + 1)
    win = data[data.valid_feat & (data.time < es_start)]
    lab = win[win.entry.notna() & (win.leg_end_time < es_start)]
    t0, t1 = win.time.min(), es_start
    edges = [t0 + (t1 - t0) * k / C.OOF_BLOCKS for k in range(C.OOF_BLOCKS + 1)]
    purge = pd.Timedelta(minutes=C.OOF_PURGE_MIN)
    parts = []
    for k in range(C.OOF_BLOCKS):
        a, b = edges[k], edges[k + 1]
        tr = lab[((lab.time < a - purge) & (lab.leg_end_time < a)) | (lab.time > b + purge)]
        m = _entry_fixed(tr, feats, rounds, rng)
        blk = win[(win.time >= a) & (win.time < b)]
        pe = m.predict(blk[feats])
        parts.append(pd.DataFrame({"p_long": pe[:, 1], "p_short": pe[:, 2]}, index=blk.index))
    return pd.concat(parts)


def candidates(df: pd.DataFrame, pl: np.ndarray, ps: np.ndarray, feats, with_target=True):
    """返回按方向对齐的候选特征表（多、空分别），以及目标与原行索引。"""
    out = []
    for side, p_s, p_o, tcol in ((1, pl, ps, "tb_long"), (-1, ps, pl, "tb_short")):
        m = (p_s >= C.META_CAND_MIN_P) & (p_s > p_o)
        if with_target:
            m &= df[tcol].to_numpy() >= 0
        if not m.any():
            continue
        sub = df[m]
        A = aligned(sub[feats], side, p_s[m], p_o[m])
        A["_y"] = sub[tcol].to_numpy() if with_target else -1
        A["_idx"] = sub.index.to_numpy()
        out.append(A)
    return pd.concat(out) if out else pd.DataFrame()


def train_meta(data, feats, fit_end, models, es_start, rounds):
    fe = pd.Timestamp(fit_end)
    horizon = pd.Timedelta(minutes=C.TB_HORIZON)
    oof = oof_stage1(data, feats, fit_end, es_start, rounds)
    fit_rows = data.loc[oof.index]
    keep = (fit_rows.time < es_start - horizon).to_numpy()
    fit_c = candidates(fit_rows[keep], oof.p_long.to_numpy()[keep], oof.p_short.to_numpy()[keep], feats)
    es_rows = data[data.valid_feat & (data.time >= es_start) & (data.time <= fe - horizon)]
    pe = models["entry"].predict(es_rows[feats], num_iteration=models["entry"].best_iteration)
    es_c = candidates(es_rows, pe[:, 1], pe[:, 2], feats)
    mf = feats + ["p_side", "p_other", "side"]
    m = lgb.train(META_PARAMS, lgb.Dataset(fit_c[mf], fit_c["_y"]), num_boost_round=2000,
                  valid_sets=[lgb.Dataset(es_c[mf], es_c["_y"])],
                  callbacks=[lgb.early_stopping(100, verbose=False)])
    info = {"meta_fit_candidates": len(fit_c), "meta_fit_win_rate": round(float(fit_c._y.mean()), 4),
            "meta_es_candidates": len(es_c), "meta_es_win_rate": round(float(es_c._y.mean()), 4),
            "meta_best_iteration": int(m.best_iteration)}
    return m, mf, info


def gates(df, pr, meta_model, mf, feats):
    """评估区间每一行：规则确认（多/空）与二次确认概率（多/空，非候选为 0）。"""
    pl, ps = pr.p_long.to_numpy(), pr.p_short.to_numpy()
    g = pd.DataFrame({"rule_l": rule_ok(df, 1), "rule_s": rule_ok(df, -1),
                      "meta_l": 0.0, "meta_s": 0.0}, index=df.index)
    c = candidates(df, pl, ps, feats, with_target=False)
    if len(c):
        pm = meta_model.predict(c[mf], num_iteration=meta_model.best_iteration)
        for side, col in ((1, "meta_l"), (-1, "meta_s")):
            sel = c["side"].to_numpy() == side
            g.loc[c["_idx"].to_numpy()[sel], col] = pm[sel]
    return g


def gated_sd(sd_base, variant, th_m):
    out = {}
    for sym, (g, pr, gt, f) in sd_base.items():
        p = pr.copy()
        if variant == "rule":
            p.loc[~gt.rule_l.to_numpy(), "p_long"] = 0.0
            p.loc[~gt.rule_s.to_numpy(), "p_short"] = 0.0
        elif variant == "meta":
            p.loc[gt.meta_l.to_numpy() < th_m, "p_long"] = 0.0
            p.loc[gt.meta_s.to_numpy() < th_m, "p_short"] = 0.0
        out[sym] = (g, p, f)
    return out


def configs():
    for x in C.EXIT_THRESHOLDS_V2:
        for k in C.STOP_SIGMA_V2:
            for e in C.ENTRY_THRESHOLDS_V2:
                yield {"variant": "none", "th_entry": e, "th_meta": None, "th_exit": x, "stop_sigma": k}
                yield {"variant": "rule", "th_entry": e, "th_meta": None, "th_exit": x, "stop_sigma": k}
                for m in C.META_THRESHOLDS:
                    yield {"variant": "meta", "th_entry": e, "th_meta": m, "th_exit": x, "stop_sigma": k}


def key(c):
    return (c["variant"], c["th_entry"], c["th_meta"], c["th_exit"], c["stop_sigma"])


def score(s):
    return s["portfolio_net_return_pct"] / max(s["portfolio_max_drawdown_pct"], 2.0) if s.get("trades") else float("-inf")


def fold_models(data, feats, fit_end):
    models, info = train_models(data, feats, fit_end)
    es_start = (pd.Timestamp(fit_end) + pd.Timedelta(minutes=1)) - pd.DateOffset(months=C.ES_MONTHS)
    meta_m, mf, minfo = train_meta(data, feats, fit_end, models, es_start, models["entry"].best_iteration)
    info.update(minfo)
    return models, meta_m, mf, info


def main():
    data = load_all()
    feats = feature_columns(data)
    feats = [f for f in feats if f not in ("tb_long", "tb_short")]
    print("rows", len(data), "features", len(feats))
    fold_res, fold_info = [], []
    for fd in C.WALK_FORWARD_FOLDS:
        models, meta_m, mf, info = fold_models(data, feats, fd["fit_end"])
        ev = data[(data.time >= fd["eval_start"]) & (data.time <= fd["eval_end"])]
        pr = predict_all(models, ev, feats)
        gt = gates(ev, pr, meta_m, mf, feats)
        cand = candidates(ev, pr.p_long.to_numpy(), pr.p_short.to_numpy(), feats)
        if len(cand):
            pm = meta_m.predict(cand[mf], num_iteration=meta_m.best_iteration)
            info["eval_meta_auc"] = round(float(roc_auc_score(cand._y, pm)), 4)
            info["eval_candidate_win_rate"] = round(float(cand._y.mean()), 4)
            for q in (0.3, 0.4, 0.5, 0.6):
                sel = pm >= q
                info[f"eval_win_rate_meta_ge_{q}"] = [int(sel.sum()), round(float(cand._y[sel].mean()), 4) if sel.any() else None]
        fold_info.append(info)
        print("fold", fd["eval_start"], json.dumps(info, ensure_ascii=False))
        sd_base = {}
        for sym, g in ev.groupby("symbol", sort=False):
            g = g.sort_values("time")
            sd_base[sym] = (g.reset_index(drop=True), pr.loc[g.index].reset_index(drop=True),
                            gt.loc[g.index].reset_index(drop=True), load_funding(sym))
        res = {}
        for cfg in configs():
            sd = gated_sd(sd_base, cfg["variant"], cfg["th_meta"])
            res[key(cfg)] = backtest(sd, cfg["th_entry"], cfg["th_exit"], cfg["stop_sigma"],
                                     fd["eval_start"], fd["eval_end"])[1]
        fold_res.append(res)
        del ev, pr, gt, sd_base

    grid = {}
    for cfg in configs():
        fs = [fr[key(cfg)] for fr in fold_res]
        nets = [f.get("portfolio_net_return_pct", 0) or 0 for f in fs]
        trades = [f.get("trades", 0) for f in fs]
        grid[key(cfg)] = {**cfg, "fold_trades": trades, "fold_net_pct": nets,
                          "fold_maxdd_pct": [f.get("portfolio_max_drawdown_pct") for f in fs],
                          "fold_win_rate": [f.get("win_rate") for f in fs], "fold_pf": [f.get("profit_factor") for f in fs],
                          "fold_avg_net_pct": [f.get("avg_net_per_trade_pct") for f in fs],
                          "median_score": round(float(np.median([score(f) for f in fs])), 3),
                          "sum_net_pct": round(sum(nets), 2),
                          "eligible": bool(min(trades) >= C.MIN_FOLD_TRADES
                                           and sum(n > 0 for n in nets) >= C.MIN_POSITIVE_FOLDS and sum(nets) > 0)}
    E = C.ENTRY_THRESHOLDS_V2
    for k, r in grid.items():
        i = E.index(r["th_entry"])
        nb = [grid[(k[0], E[j], k[2], k[3], k[4])]["median_score"] for j in (i - 1, i, i + 1) if 0 <= j < len(E)]
        r["smoothed_score"] = round(float(np.mean([v if np.isfinite(v) else -10.0 for v in nb])), 3)
    rows = list(grid.values())
    for v in ("none", "rule", "meta"):
        print("== best", v)
        for r in sorted([r for r in rows if r["variant"] == v], key=lambda r: -r["smoothed_score"])[:5]:
            print({k: r[k] for k in ("th_entry", "th_meta", "th_exit", "stop_sigma", "fold_trades", "fold_net_pct",
                                     "fold_maxdd_pct", "fold_avg_net_pct", "median_score", "smoothed_score", "eligible")})
    eligible = [r for r in rows if r["eligible"]]
    best = max(eligible or rows, key=lambda r: (r["smoothed_score"], r["median_score"]))
    print("SELECTED", best, "dev_passed", bool(eligible), "eligible", len(eligible), "/", len(rows))

    out = C.ARTIFACT_DIR_V2; (out / "models").mkdir(parents=True, exist_ok=True)
    (out / "walk_forward_grid.json").write_text(json.dumps(rows, indent=1, ensure_ascii=False))
    frozen = {"dev_passed": bool(eligible), "selected": {k: best[k] for k in ("variant", "th_entry", "th_meta", "th_exit", "stop_sigma")},
              "selected_row": best, "walk_forward_folds": fold_info, "feature_columns": feats}
    if eligible:
        models, meta_m, mf, finfo = fold_models(data, feats, C.DEV_END)
        for k, m in models.items():
            m.save_model(str(out / "models" / f"{k}.txt"), num_iteration=m.best_iteration)
        meta_m.save_model(str(out / "models" / "meta.txt"), num_iteration=meta_m.best_iteration)
        frozen.update(final_model=finfo, meta_feature_columns=mf,
                      model_sha256={p.stem: sha(p) for p in sorted((out / "models").glob("*.txt"))})
    frozen.update(dataset_sha256={s: sha(C.DATA_DIR / f"ds2_{s}.parquet") for s in C.SYMBOLS},
                  code_sha256={p.name: sha(p) for p in sorted(C.ROOT.glob("*.py"))})
    (out / "frozen_selection.json").write_text(json.dumps(frozen, indent=2, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
