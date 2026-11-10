"""主方案：多周期特征模型在“急跌后 / 急涨后”的候选点上预测这笔单扣成本后的净收益，只在预测为正时开仓。

- 每个 (TP, SL) 组合、多空各一个 LightGBM 回归模型，目标 = 候选点 t+1 开盘进场后的真实净收益
  （止盈 / 止损 / 12 小时超时三种结局，含手续费与滑点）；
- 4 个半年滚动前推折（评估 2023H1 … 2024H2）；训练只用标签在 fit_end 之前已完全确定的候选点
  （time ≤ fit_end − HORIZON），最后 3 个月早停；训练集每 3 个候选取 1 个（相邻分钟几乎重复）；
- 开仓条件：预测净收益 ≥ margin；
- 选择规则（预先登记）：配置得分 = 各折 净收益/max(回撤,2%) 中位数；平滑得分 = 相邻 margin（含自身）平均；
  合格 = 每折交易 ≥ 30、≥ 3/4 折为正、合计 > 0；无合格者 → dev 未通过，不运行 OOS。
输出 artifacts/signal_grid.json、artifacts/signal_folds.json（通过时另存模型与冻结文件）
"""
from __future__ import annotations

import hashlib
import json

import lightgbm as lgb
import numpy as np
import pandas as pd
from scipy.stats import spearmanr

import wick_config as W
import wick_data as D
from wick_backtest import run_signal, summarize

FOLDS = [("2022-12-31 23:59", "2023-01-01", "2023-06-30 23:59"), ("2023-06-30 23:59", "2023-07-01", "2023-12-31 23:59"),
         ("2023-12-31 23:59", "2024-01-01", "2024-06-30 23:59"), ("2024-06-30 23:59", "2024-07-01", "2024-12-31 23:59")]
MARGINS = [0.0, 0.0005, 0.0010, 0.0015, 0.0020, 0.0030]
ES_MONTHS = 3
PARAMS = dict(objective="regression", metric="l2", learning_rate=0.03, num_leaves=31, min_data_in_leaf=2000,
              feature_fraction=0.6, bagging_fraction=0.7, bagging_freq=1, lambda_l2=20.0, verbose=-1,
              seed=W.RANDOM_SEED, num_threads=4, deterministic=True)
MIN_FOLD_TRADES, MIN_POSITIVE_FOLDS = 30, 3


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def load():
    syms = [s for s in W.SYMBOLS if (W.DATA_DIR / f"cand_{s}.parquet").exists()]
    cand = pd.concat([pd.read_parquet(W.DATA_DIR / f"cand_{s}.parquet") for s in syms], ignore_index=True)
    bars = {s: pd.read_parquet(W.DATA_DIR / f"bars_{s}.parquet") for s in syms}
    return syms, cand, bars


def fit_model(cand, feats, ycol, side, fit_end):
    fe = pd.Timestamp(fit_end)
    es_start = (fe + pd.Timedelta(minutes=1)) - pd.DateOffset(months=ES_MONTHS)
    hz = pd.Timedelta(minutes=D.HORIZON)
    base = cand[(cand.side == side) & cand[ycol].notna() & (cand.time <= fe - hz)]
    es = base[base.time >= es_start]
    fit = base[(base.time < es_start - hz) & (base.bar_idx % 3 == 0)]
    m = lgb.train(PARAMS, lgb.Dataset(fit[feats], fit[ycol]), num_boost_round=1500,
                  valid_sets=[lgb.Dataset(es[feats], es[ycol])], callbacks=[lgb.early_stopping(100, verbose=False)])
    return m, {"fit_rows": len(fit), "es_rows": len(es), "best_iteration": int(m.best_iteration)}


def scores_for(bars, cand_eval, pred):
    """把候选点预测写回每个币的逐分钟数组（非候选为 -inf）。"""
    out = {}
    for sym, b in bars.items():
        sl_ = np.full(len(b), -np.inf); ss = np.full(len(b), -np.inf)
        c = cand_eval[cand_eval.symbol == sym]
        p = pred[c.index.to_numpy()]
        L = (c.side == 1).to_numpy()
        sl_[c.bar_idx.to_numpy()[L]] = p[L]; ss[c.bar_idx.to_numpy()[~L]] = p[~L]
        out[sym] = (sl_, ss)
    return out


def main():
    syms, cand, bars = load()
    feats = [c for c in cand.columns if c not in ("symbol", "time", "open_time", "side", "bar_idx") and not c.startswith("y_")]
    fund = {s: D.funding(s) for s in syms}
    print("symbols", len(syms), "candidates", len(cand), "features", len(feats), flush=True)
    res, fold_info = {}, []
    for fit_end, a, b in FOLDS:
        ev = cand[(cand.time >= a) & (cand.time <= b)]
        for tp, sl in D.COMBOS:
            nm = D.combo_name(tp, sl); ycol = f"y_{nm}"
            pred = pd.Series(np.nan, index=ev.index)
            info = {"fold": a, "combo": nm}
            for side, tag in ((1, "long"), (-1, "short")):
                m, mi = fit_model(cand, feats, ycol, side, fit_end)
                e = ev[ev.side == side]
                p = m.predict(e[feats], num_iteration=m.best_iteration)
                pred.loc[e.index] = p
                ok = e[ycol].notna().to_numpy()
                y = e[ycol].to_numpy()[ok]; pp = p[ok]
                top = pp >= np.quantile(pp, 0.9)
                info[tag] = {**mi, "ic": round(float(spearmanr(pp, y).statistic), 4),
                             "all_avg_net_pct": round(float(y.mean() * 100), 4),
                             "top10pct_avg_net_pct": round(float(y[top].mean() * 100), 4),
                             "pred_q50_q90_q99_pct": [round(float(np.quantile(pp, q) * 100), 3) for q in (.5, .9, .99)],
                             "share_pred_positive": round(float((pp > 0).mean()), 4)}
            fold_info.append(info)
            print(json.dumps(info, ensure_ascii=False), flush=True)
            sc = scores_for(bars, ev, pred)
            for mg in MARGINS:
                tr = pd.concat([run_signal(bars[s], sc[s][0], sc[s][1], mg, tp, sl, D.HORIZON, a, b, fund[s]) for s in syms],
                               ignore_index=True)
                res.setdefault((nm, mg), []).append(summarize(tr, len(syms), a, b))
    rows = {}
    for (nm, mg), fs in res.items():
        nets = [f.get("portfolio_net_return_pct", 0) or 0 for f in fs]; trades = [f.get("trades", 0) for f in fs]
        sc = [f["portfolio_net_return_pct"] / max(f["portfolio_max_drawdown_pct"], 2.0) if f.get("trades") else -10.0 for f in fs]
        rows[(nm, mg)] = {"combo": nm, "margin": mg, "fold_trades": trades, "fold_net_pct": nets,
                          "fold_maxdd_pct": [f.get("portfolio_max_drawdown_pct") for f in fs],
                          "fold_win_rate": [f.get("win_rate") for f in fs], "fold_avg_net_pct": [f.get("avg_net_pct") for f in fs],
                          "median_score": round(float(np.median(sc)), 3), "sum_net_pct": round(sum(nets), 2),
                          "eligible": bool(min(trades) >= MIN_FOLD_TRADES and sum(n > 0 for n in nets) >= MIN_POSITIVE_FOLDS and sum(nets) > 0)}
    for (nm, mg), r in rows.items():
        i = MARGINS.index(mg)
        r["smoothed_score"] = round(float(np.mean([rows[(nm, MARGINS[j])]["median_score"] for j in (i - 1, i, i + 1) if 0 <= j < len(MARGINS)])), 3)
    out = sorted(rows.values(), key=lambda r: -r["smoothed_score"])
    W.ARTIFACT_DIR.mkdir(exist_ok=True)
    (W.ARTIFACT_DIR / "signal_grid.json").write_text(json.dumps(out, indent=1, ensure_ascii=False))
    (W.ARTIFACT_DIR / "signal_folds.json").write_text(json.dumps(fold_info, indent=1, ensure_ascii=False))
    el = [r for r in out if r["eligible"]]
    print("eligible", len(el), "/", len(out))
    for r in out[:12]:
        print({k: r[k] for k in ("combo", "margin", "fold_trades", "fold_net_pct", "fold_maxdd_pct", "fold_win_rate",
                                 "fold_avg_net_pct", "smoothed_score", "eligible")})


if __name__ == "__main__":
    main()
