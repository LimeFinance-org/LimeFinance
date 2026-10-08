#!/usr/bin/env python3
"""Development-only ensemble of daily LambdaRank and side-specific logistic scores."""

from __future__ import annotations

import json

import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

import ranked_research as rr
from compare_variants import add_time_features


RESULTS = rr.RESULTS
CONFIGS_TO_TEST = (9, 14)
WEIGHTS = (0.0, 0.25, 0.50, 0.75, 1.0)  # ranker weight; remainder is logistic


def _ranker(train: pd.DataFrame, score: pd.DataFrame, y: np.ndarray, features: list[str]) -> np.ndarray:
    if len(np.unique(y)) < 2:
        return np.full(len(score), float(y.mean()) if len(y) else 0.0)
    work = train.copy()
    work["_label"] = y
    work["_day"] = pd.to_datetime(work.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d")
    work = work.sort_values(["_day", "signal_time", "symbol"], kind="stable")
    groups = work.groupby("_day", sort=False).size().to_numpy(dtype=np.int32)
    model = lgb.LGBMRanker(
        objective="lambdarank", metric="ndcg", label_gain=[0, 1],
        n_estimators=250, learning_rate=0.03, num_leaves=15, max_depth=4,
        min_child_samples=300, reg_alpha=0.5, reg_lambda=5.0,
        random_state=20260811, n_jobs=-1, verbosity=-1,
    )
    model.fit(work[features].replace([np.inf, -np.inf], np.nan).fillna(0.0), work["_label"].to_numpy(), group=groups)
    return model.predict(score[features].replace([np.inf, -np.inf], np.nan).fillna(0.0))


def _logit(train: pd.DataFrame, score: pd.DataFrame, y: np.ndarray, features: list[str]) -> np.ndarray:
    output = np.zeros(len(score), dtype=float)
    for side in (-1, 1):
        train_mask = train.side.to_numpy() == side
        score_mask = score.side.to_numpy() == side
        if not score_mask.any():
            continue
        if len(np.unique(y[train_mask])) < 2:
            output[score.index[score_mask].to_numpy("int64")] = float(y[train_mask].mean())
            continue
        model = Pipeline([
            ("scale", StandardScaler()),
            ("logit", LogisticRegression(C=0.30, class_weight="balanced", max_iter=300, random_state=20260811)),
        ])
        model.fit(train.loc[train_mask, features].replace([np.inf, -np.inf], np.nan).fillna(0.0), y[train_mask])
        output[score.index[score_mask].to_numpy("int64")] = model.predict_proba(score.loc[score_mask, features].replace([np.inf, -np.inf], np.nan).fillna(0.0))[:, 1]
    return output


def daily_percentile(frame: pd.DataFrame, values: np.ndarray, start_ms: int, end_ms: int) -> np.ndarray:
    output = np.zeros(len(frame), dtype=float)
    mask = (frame.signal_time >= start_ms) & (frame.signal_time < end_ms)
    subset = frame.loc[mask, ["signal_time"]].copy()
    subset["day"] = pd.to_datetime(subset.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d")
    subset["score"] = values[subset.index]
    ranked = subset.groupby("day")["score"].rank(method="average", pct=True)
    output[subset.index.to_numpy("int64")] = ranked.reindex(subset.index).to_numpy()
    return output


def combined_score(train: pd.DataFrame, score: pd.DataFrame, y: np.ndarray, features: list[str], weight: float, start_ms: int, end_ms: int) -> np.ndarray:
    ranker = _ranker(train, score, y, features)
    logit = _logit(train, score, y, features)
    ranker_pct = daily_percentile(score, ranker, start_ms, end_ms)
    logit_pct = daily_percentile(score, logit, start_ms, end_ms)
    return weight * ranker_pct + (1.0 - weight) * logit_pct


def main() -> None:
    audit = json.loads(rr.EMA_AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    oos_end = int(audit["study_end_exclusive_ms"])
    events = add_time_features(pd.read_csv(RESULTS / "candidate_events.csv"))
    cached = np.load(RESULTS / "labels_and_exits.npz")
    labels, exits = cached["labels"], cached["exits"]
    features = rr.FEATURES + ["hour_sin", "hour_cos", "weekday"]
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]
    rows: list[dict[str, object]] = []
    for config_index in CONFIGS_TO_TEST:
        for weight in WEIGHTS:
            for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
                train = events[(events.signal_time >= train_start) & (events.signal_time < train_end)]
                y = (labels[train.index, config_index] > 0).astype(int)
                scores = combined_score(train, events, y, features, weight, train_end, val_end)
                metric = rr.select_and_measure(events, scores, labels[:, config_index], exits[:, config_index], train_end, val_end)
                rows.append({"config_index": config_index, "ranker_weight": weight, "fold": fold_index, **metric})
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "ensemble_development_folds.csv", index=False)
    summary = frame.groupby(["config_index", "ranker_weight"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= rr.TOP_PER_DAY
    selected = summary[summary.eligible_frequency].sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "config_index", "ranker_weight"], ascending=[False, False, True, True], kind="stable",
    ).iloc[0]
    summary["selected_for_oos"] = (summary.config_index == int(selected.config_index)) & (summary.ranker_weight == float(selected.ranker_weight))
    summary.to_csv(RESULTS / "ensemble_development_summary.csv", index=False)
    train = events[(events.signal_time >= start_ms) & (events.signal_time < dev_end)]
    selected_index = int(selected.config_index)
    weight = float(selected.ranker_weight)
    scores = combined_score(train, events, (labels[train.index, selected_index] > 0).astype(int), features, weight, dev_end, oos_end)
    metric = rr.select_and_measure(events, scores, labels[:, selected_index], exits[:, selected_index], dev_end, oos_end)
    output = {
        "status": "PASS", "selected_config_index": selected_index, "ranker_weight": weight,
        "risk_pct": [0.01, 0.03, 0.05, 0.10, 0.15][selected_index // 3] * 100,
        "hold_bars": [20, 60, 240][selected_index % 3],
        "selection_rule": "three development folds only; daily percentiles; max minimum fold net then win rate",
        "development_selected": selected.to_dict(), "old_oos_diagnostic": metric,
        "real_orders_allowed": False,
    }
    (RESULTS / "ensemble_selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
